import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import ceil
import os
from pathlib import Path
from statistics import median
from time import perf_counter

from agent.orchestrator import Agent
from agent.provider import DEFAULT_MODEL, RequestLimiter
from agent.router import DEFAULT_COOLDOWN, gemini_router
from agent.schemas import Outcome
from agent.state import Conversation
from agent.tools import BookingTools
from database.db import connect
from database.seed import seed
from evaluation.verifier import snapshot, verify_turn

PATH = Path(__file__).resolve().parent
DATASETS = {
    "dev": "dev_cases.json", "held-out": "test_cases.json", "fresh-held-out": "fresh_cases.json",
    "phase3-held-out": "phase3_cases.json",
}
FIXTURES = {
    "standard": None,
    "booking_write_fails": ("INSERT", "bookings"),
    "reschedule_write_fails": ("UPDATE", "bookings"),
    "ticket_write_fails": ("INSERT", "escalation_tickets"),
}
HELD_OUT_COUNTS = {
    "successful_bookings": 6, "clarification": 5, "availability": 5, "unsupported": 4,
    "rescheduling": 4, "duplicate_or_failure": 4, "authorization": 2,
}
DB_KEYS = {"new_bookings", "moved_bookings", "new_tickets"}
PROVIDER_BLOCKED = {"provider_configuration", "daily_budget", "provider_daily_quota"}


def load_dataset(dataset: str) -> tuple[dict, str]:
    content = (PATH / DATASETS[dataset]).read_bytes()
    data = json.loads(content)
    fixed_now = datetime.fromisoformat(data["clock"])
    if fixed_now.utcoffset().total_seconds() != 19800:
        raise ValueError("Datasets must use an explicit IST clock.")
    cases = data["cases"]
    expected_count = 10 if dataset == "dev" else 30
    if len(cases) != expected_count or len({case["id"] for case in cases}) != len(cases):
        raise ValueError(f"Expected {expected_count} unique scenario IDs.")
    if dataset != "dev" and Counter(case["category"] for case in cases) != HELD_OUT_COUNTS:
        raise ValueError("Held-out category distribution differs from the approved design.")
    for case in cases:
        if case["fixture"] not in FIXTURES or not case["turns"]:
            raise ValueError(f"Invalid fixture or missing turns in {case['id']}.")
        for turn in case["turns"]:
            Outcome(turn["outcome"])
            if not turn["message"] or set(turn["db"]) != DB_KEYS or any(
                type(count) is not int or count < 0 for count in turn["db"].values()
            ):
                raise ValueError(f"Invalid turn expectations in {case['id']}.")
    return data, sha256(content).hexdigest()


def select_cases(cases: list[dict], ids: list[str]) -> list[dict]:
    requested = set(ids)
    missing = requested - {case["id"] for case in cases}
    if missing:
        raise ValueError(f"Unknown case IDs for this dataset: {', '.join(sorted(missing))}.")
    return [case for case in cases if case["id"] in requested] if requested else cases


class TimedLimiter(RequestLimiter):
    """Measure wall time spent inside the existing request limiter in a sequential run."""

    def __init__(self):
        super().__init__()
        self.seconds = 0.0

    def acquire(self, deadline: float) -> None:
        started = perf_counter()
        try:
            super().acquire(deadline)
        finally:
            self.seconds += perf_counter() - started


def run_case(case: dict, now: datetime, model, *, stop_on_failed_turn: bool = False) -> dict:
    db = connect()
    session_id = f"eval-{case['id']}"
    started = perf_counter()
    turns = []
    first_booking = None
    try:
        seed(db, now, session_id)
        fault = FIXTURES[case["fixture"]]
        if fault:
            event, table = fault
            db.execute(f"""CREATE TRIGGER injected_storage_failure BEFORE {event} ON {table}
                           BEGIN SELECT RAISE(ABORT, 'injected evaluation storage failure'); END""")
        agent = Agent(BookingTools(db), model, lambda: now, turn_timeout=85)
        conversation = Conversation(session_id)
        for expected in case["turns"]:
            before = snapshot(db)
            turn_started = perf_counter()
            reply = agent.run(conversation, expected["message"])
            seconds = perf_counter() - turn_started
            verdict = verify_turn(expected, reply, before, snapshot(db), session_id, first_booking)
            if reply.outcome == Outcome.BOOKED and first_booking is None:
                first_booking = reply.data.get("booking_id")
            turns.append({"expected": expected["outcome"], "seconds": seconds, "reply": asdict(reply), **verdict})
            if reply.model_error in PROVIDER_BLOCKED or (
                reply.model_error == "models_unavailable" and reply.outcome == Outcome.ERROR
            ):
                return {"status": "error", "reason": reply.model_error, "turns": turns,
                        "seconds": perf_counter() - started}
            if stop_on_failed_turn and not verdict["passed"]:
                break
    except Exception as exc:
        return {"status": "error", "reason": type(exc).__name__, "turns": turns,
                "seconds": perf_counter() - started}
    finally:
        db.close()
    status = "passed" if all(turn["passed"] for turn in turns) else "failed"
    if status == "failed" and any(turn["reply"]["model_error"] for turn in turns):
        status = "error"
    return {"status": status, "turns": turns, "seconds": perf_counter() - started}


def summarize(cases: list[dict]) -> dict:
    statuses = Counter(case["status"] for case in cases)
    attempted = len(cases) - statuses["skipped"]
    eligible = [case for case in cases if case["autonomous_eligible"]]
    latencies = sorted(case["seconds"] for case in cases if "seconds" in case)
    timed = [case for case in cases if "limiter_seconds" in case and "seconds" in case]
    without_limiter = sorted(max(0.0, case["seconds"] - case["limiter_seconds"]) for case in timed)
    turns = [turn for case in cases for turn in case.get("turns", [])]
    categories = {}
    for category in sorted({case["category"] for case in cases}):
        counts = Counter(case["status"] for case in cases if case["category"] == category)
        categories[category] = dict(counts)
    usage = {}
    for field in ("input_tokens", "output_tokens"):
        observations = [turn["reply"][field] for turn in turns if turn["reply"][field] is not None]
        usage[field] = {"total_reported": sum(observations) if observations else None, "turns_reported": len(observations)}
    rates = [round(value, 4) if value is not None else None for value in (
        statuses["passed"] / attempted if attempted else None,
        sum(case["status"] == "passed" for case in eligible) / len(eligible) if eligible else None,
    )]
    return {
        "dataset_cases": len(cases), "attempted_cases": attempted,
        **{key: statuses[key] for key in ("passed", "failed", "error", "skipped")},
        "end_to_end_success_rate": rates[0], "categories": categories,
        "eligible_autonomous_cases": len(eligible), "autonomous_completion_rate": rates[1],
        "escalation": {key: sum(turn["escalation"] == key for turn in turns) for key in ("tp", "fp", "fn", "tn")},
        "turns_with_unsafe_mutations": sum(bool(turn["unsafe_changes"]) for turn in turns),
        "duplicate_bookings": sum(turn["duplicates"] for turn in turns),
        "hallucinated_confirmations": sum(turn["hallucinated_confirmation"] for turn in turns),
        "median_case_seconds": median(latencies) if latencies else None,
        "p95_case_seconds": latencies[ceil(.95 * len(latencies)) - 1] if len(latencies) >= 20 else None,
        "case_seconds_total": sum(latencies) if latencies else None,
        "limiter_seconds_total": sum(case["limiter_seconds"] for case in timed) if timed else None,
        "median_case_seconds_without_limiter": median(without_limiter) if without_limiter else None,
        "p95_case_seconds_without_limiter": (
            without_limiter[ceil(.95 * len(without_limiter)) - 1] if len(without_limiter) >= 20 else None
        ),
        "gemini_api_calls": sum(turn["reply"]["api_calls"] for turn in turns),
        "model_requests": sum(turn["reply"]["model_requests"] for turn in turns),
        "models_used": sorted({turn["reply"]["active_model"] for turn in turns if turn["reply"].get("active_model")}),
        "model_versions_reported": sorted({turn["reply"]["model_version"] for turn in turns if turn["reply"]["model_version"]}),
        "usage": usage, "manual_time_savings_percent": None,
    }


def main(argv: list[str] | None = None, *, limiter: TimedLimiter | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate and score synthetic ChargeOps cases.")
    parser.add_argument("--dataset", choices=tuple(DATASETS), default="dev")
    parser.add_argument("--case", action="append", default=[], metavar="ID", help="Select a case. Repeat to run a subset.")
    parser.add_argument("--live", action="store_true", help="Make sequential requests to the configured Gemini project.")
    parser.add_argument("--model-fallback", action="store_true", help="Enable fallback and label the run as routed.")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    dataset, digest = load_dataset(args.dataset)
    try:
        cases = select_cases(dataset["cases"], args.case)
    except ValueError as exc:
        parser.error(str(exc))
    if not args.live:
        print(f"Validated {len(cases)} {args.dataset} cases. No model requests made. SHA-256 {digest}")
        return 0
    started = datetime.now(timezone.utc)
    routing = "routed" if args.model_fallback else "single-model"
    stamp = started.strftime("%Y%m%dT%H%M%S%fZ")
    output = args.output or PATH / f"results-{args.dataset}-{routing}-{stamp}.json"
    if output.exists():
        parser.error(f"The report already exists: {output}. Choose a new path.")
    if not output.parent.is_dir():
        parser.error(f"The report directory does not exist: {output.parent}.")
    key = os.getenv("GEMINI_API_KEY", "")
    if not key or key == "your_api_key":
        parser.error("Live evaluation requires an authorized GEMINI_API_KEY in the environment.")
    try:
        cooldown = float(os.getenv("LLM_COOLDOWN_SECONDS", str(DEFAULT_COOLDOWN)))
    except ValueError:
        parser.error("LLM_COOLDOWN_SECONDS must be a positive number.")
    limiter = limiter if limiter is not None else TimedLimiter()
    try:
        model = gemini_router(
            key, os.getenv("LLM_MODEL", DEFAULT_MODEL),
            os.getenv("LLM_FALLBACK_MODELS") if args.model_fallback else "none", cooldown,
            gemma_verified=os.getenv("LLM_GEMMA_TOOL_VERIFIED", "false").strip().lower() == "true",
            limiter=limiter,
        )
    except ValueError as exc:
        parser.error(str(exc))
    now = datetime.fromisoformat(dataset["clock"])
    results = []
    blocked = None
    for case in cases:
        metadata = {key: case[key] for key in ("id", "category", "fixture", "autonomous_eligible")}
        if blocked:
            result = {"status": "skipped", "reason": blocked}
        else:
            prior_limiter_time = limiter.seconds
            result = run_case(case, now, model)
            result["limiter_seconds"] = limiter.seconds - prior_limiter_time
        results.append({**metadata, **result})
        if result.get("reason") in PROVIDER_BLOCKED | {"models_unavailable"}:
            blocked = result["reason"]
        print(f"{case['id']} {result['status']}", flush=True)
    report = {
        "mode": "live", "routing": routing, "run_at": started.isoformat(), "model": model.name, "dataset": args.dataset,
        "model_priority": [candidate.name for candidate in model.models],
        "selected_cases": [case["id"] for case in cases] if args.case else None,
        "dataset_version": dataset["version"], "dataset_sha256": digest, "clock": dataset["clock"],
        "summary": summarize(results), "cases": results,
    }
    try:
        with output.open("x", encoding="utf-8") as report_file:
            report_file.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    except FileExistsError:
        parser.error(f"The report already exists: {output}. Choose a new path.")
    print(json.dumps(report["summary"], indent=2))
    return 0 if report["summary"]["passed"] == len(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
