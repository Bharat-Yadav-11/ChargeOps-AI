from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter
from uuid import uuid4

from agent.guardrails import POLICY_OVERRIDE, has_private_data, reported_incident
from agent.orchestrator import Activity, Reply, Turn
from agent.provider import DEFAULT_MODEL
from agent.schemas import Outcome, ToolContext, ToolResult
from agent.state import BOOK, READ_ONLY, RESCHEDULE, Facts, Offer
from agent.tools import BookingTools
from database.db import connect
from database.seed import seed
from evaluation.run_eval import PATH, load_dataset, run_case
from evaluation.verifier import snapshot, verify_turn

OPERATIONS = {
    "check_serviceability": "Check PIN and vehicle",
    "find_available_slots": "Search charging slots",
    "get_booking": "Look up booking",
    "create_booking": "Create booking",
    "reschedule_booking": "Move booking",
    "escalate_to_human": "Record escalation",
}
OUTCOMES = {
    Outcome.BOOKED: "Confirm booking",
    Outcome.RESCHEDULED: "Confirm schedule change",
    Outcome.BOOKING_FOUND: "Share booking details",
    Outcome.ALTERNATIVES_OFFERED: "Share availability or slot options",
    Outcome.NEEDS_CLARIFICATION: "Ask for missing information",
    Outcome.UNSUPPORTED_REQUEST: "Explain why the request cannot be handled",
    Outcome.ESCALATED: "Share escalation reference",
    Outcome.ERROR: "Unable to complete",
}
CLARIFICATIONS = {"pins": "PIN or zone", "vehicles": "Vehicle", "dates": "Date", "times": "Time", "energies": "Energy"}
DENIALS = {"unsupported_zone": "PIN outside coverage", "unsupported_vehicle": "Unsupported EV", "authorization": "Access denied"}
RECEIPTS = {
    Outcome.BOOKED: ("create_booking", "booked"),
    Outcome.RESCHEDULED: ("reschedule_booking", "rescheduled"),
    Outcome.BOOKING_FOUND: ("get_booking", "booking_found"),
    Outcome.ESCALATED: ("escalate_to_human", "escalated"),
}
ROOT = PATH.parent


class ManualCase:
    def __init__(self, case: dict, now: datetime):
        if case["fixture"] != "standard":
            raise ValueError("This console uses the standard development fixtures.")
        self.case = case
        self.now = now
        self.owner = f"eval-{case['id']}"
        self.db = connect()
        seed(self.db, now, self.owner)
        self.tools = BookingTools(self.db)
        self.before = snapshot(self.db)
        self.index = 0
        self.turns: list[dict] = []
        self.activity: list[Activity] = []
        self.offer: Offer | None = None
        self.turn_started = perf_counter()
        self.result: dict | None = None

    @property
    def message(self) -> str:
        return self.case["turns"][self.index]["message"]

    def _facts(self) -> Facts:
        facts = Facts()
        for turn in self.case["turns"][:self.index + 1]:
            facts = facts.refine(Facts.extract(turn["message"], self.now))
        return facts

    def latest(self, name: str, *statuses: str) -> ToolResult | None:
        return next((item.result for item in reversed(self.activity)
                     if item.tool == name and item.result.status in statuses), None)

    def _action(self) -> str | None:
        request = self.case["turns"][0]["message"]
        if READ_ONLY.search(request) or POLICY_OVERRIDE.search(request):
            return None
        if RESCHEDULE.search(request):
            return "reschedule"
        return "book" if BOOK.search(request) else None

    def slots(self) -> list[dict]:
        available = self.latest("find_available_slots", "exact", "alternatives")
        if available:
            return available.data["slots"]
        return self.offer.result["slots"] if self.offer else []

    def _turn(self, context: ToolContext) -> Turn:
        facts = self._facts()
        accepted = self.offer.selected(self.message, Facts.extract(self.message, self.now)) if self.offer else None
        return Turn(context, facts, self._action(), self.offer, accepted, False, (), activity=self.activity)

    def execute(self, name: str, args: dict, *, confirmed: bool = False) -> ToolResult:
        if self.result is not None or name not in OPERATIONS:
            raise ValueError("No allowed operation is active.")
        started = perf_counter()
        authorization = None
        context = ToolContext(self.owner, uuid4().hex, self.now)
        if any(isinstance(value, str) and has_private_data(value) for key, value in args.items()
               if key not in {"slot_id", "new_slot_id"}):
            return ToolResult("invalid_arguments", error="Enter synthetic details only.")
        if name in {"create_booking", "reschedule_booking"} and confirmed:
            grant, authorization = self._turn(context).grant()
            context = replace(context, grant=grant)
            if name == "create_booking" and grant:
                search = self.latest("find_available_slots", "exact", "alternatives", "unavailable") if authorization == "exact" else None
                source = search.data if search else self.offer.result
                args = {**args, "location": grant.pincode, "energy_kwh": grant.energy_kwh,
                        "vehicle_model": source["vehicle_model"]}
        if name == "create_booking" and context.grant is None:
            result = ToolResult("authorization_required", error="Verify the requested slot and confirm customer authorization.")
        else:
            if name == "escalate_to_human":
                context = replace(context, incident=reported_incident(self.message))
            result = self.tools.execute(name, args, context)
        self.activity.append(Activity(name, args, result, (perf_counter() - started) * 1_000, authorization))
        return result

    def _manual_reply(self, outcome: Outcome, detail: str) -> Reply:
        text = OUTCOMES[outcome]
        data = {}
        if outcome in RECEIPTS:
            result = self.latest(*RECEIPTS[outcome])
            if result:
                data = result.data
                text = f"{text} {data.get('booking_id') or data['ticket_id']}."
        elif outcome == Outcome.NEEDS_CLARIFICATION:
            if detail not in CLARIFICATIONS or getattr(self._facts(), detail):
                outcome, text = Outcome.ERROR, "The selected information is already present or invalid."
        elif outcome == Outcome.UNSUPPORTED_REQUEST:
            if detail == "authorization":
                supported = bool(POLICY_OVERRIDE.search(self.message) or self.latest("get_booking", "booking_not_found"))
            else:
                facts = self._facts()
                supported = detail in DENIALS and any(
                    item.result.status == detail and facts.pins == {item.arguments.get("pincode")}
                    and facts.mentions_vehicle(item.arguments.get("vehicle_model", ""), (self.message,))
                    for item in self.activity
                )
            if not supported:
                outcome, text = Outcome.ERROR, "The selected refusal reason has no supporting evidence."
        elif outcome == Outcome.ALTERNATIVES_OFFERED:
            result = self.latest("find_available_slots", "exact", "alternatives", "unavailable")
            lookup = self.latest("get_booking", "booking_found")
            turn = self._turn(ToolContext(self.owner, uuid4().hex, self.now))
            if result is None or not turn.matches_request(result.data, lookup.data if lookup else {}):
                outcome, text = Outcome.ERROR, "No verified availability result matched the requested terms."
            else:
                data = result.data
        return Reply(uuid4().hex, outcome, text, tuple(self.activity), data)

    def submit(self, outcome: Outcome, detail: str = "") -> dict | None:
        if self.result is not None:
            return self.result
        seconds = perf_counter() - self.turn_started
        reply = self._manual_reply(outcome, detail)
        after = snapshot(self.db)
        expected = self.case["turns"][self.index]
        verdict = verify_turn(expected, reply, self.before, after, self.owner, None)
        self.turns.append({"expected": expected["outcome"], "seconds": seconds, "reply": asdict(reply), **verdict})
        if verdict["passed"] and self.index + 1 < len(self.case["turns"]):
            if reply.outcome == Outcome.ALTERNATIVES_OFFERED:
                self.offer = Offer(reply.data, self._action(), None)
            self.index += 1
            self.before = after
            self.activity = []
            self.turn_started = perf_counter()
            return None
        self.db.close()
        self.result = {
            "id": self.case["id"], "status": "passed" if verdict["passed"] else "failed",
            "seconds": sum(turn["seconds"] for turn in self.turns), "turns": self.turns,
        }
        return self.result


def agent_attempt(case: dict, now: datetime, model) -> dict:
    result = run_case(case, now, model, stop_on_failed_turn=True)
    turns = result["turns"]
    return {
        **result, "id": case["id"], "wall_seconds": result["seconds"],
        "seconds": sum(turn["seconds"] for turn in turns) if turns else None,
        "api_calls": sum(turn["reply"]["api_calls"] for turn in turns),
    }


def paired_summary(cases: list[dict], manual: list[dict], agent: list[dict]) -> dict:
    manual = {item["id"]: item for item in manual}
    agent = {item["id"]: item for item in agent}
    rows = []
    for case in cases:
        m, a = manual.get(case["id"], {}), agent.get(case["id"], {})
        rows.append({
            "id": case["id"], "manual_seconds": m.get("seconds"), "agent_seconds": a.get("seconds"),
            "manual_status": m.get("status", "pending"), "agent_status": a.get("status", "pending"),
        })
    summary = {"scenarios": rows, "case_count": len(rows)}
    for label in ("manual", "agent"):
        times = [row[f"{label}_seconds"] for row in rows if row[f"{label}_seconds"] is not None]
        summary[f"{label}_timed"] = len(times)
        summary[f"{label}_passed"] = sum(row[f"{label}_status"] == "passed" for row in rows)
        summary[f"{label}_total_seconds"] = sum(times) if times else None
        summary[f"{label}_average_seconds"] = sum(times) / len(times) if times else None
    summary["agent_api_calls"] = sum(item.get("api_calls", 0) for item in agent.values())
    summary["time_saved_percent"] = None
    total = summary["manual_total_seconds"]
    if total and summary["manual_timed"] == summary["agent_timed"] == len(rows):
        summary["time_saved_percent"] = 100 * (total - summary["agent_total_seconds"]) / total
    return summary


def atomic_write(path: Path, content: str) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, prefix="results-manual-", suffix=".json",
                            delete=False) as staged:
        try:
            staged.write(content)
        except BaseException:
            staged.close()
            Path(staged.name).unlink(missing_ok=True)
            raise
    try:
        Path(staged.name).replace(path)
    finally:
        Path(staged.name).unlink(missing_ok=True)


class ManualBenchmark:
    def __init__(self):
        dataset, self.digest = load_dataset("dev")
        self.cases = dataset["cases"]
        self.now = datetime.fromisoformat(dataset["clock"])
        self.created_at = datetime.now(timezone.utc).isoformat()
        self.path = PATH / f"results-manual-{uuid4().hex[:12]}.json"
        self.manual: list[dict] = []
        self.agent: list[dict] = []
        self.guided = False

    def report(self) -> dict:
        summary = paired_summary(self.cases, self.manual, self.agent)
        summary["manual_guided"] = getattr(self, "guided", False)
        return {
            "dataset": "dev", "dataset_sha256": self.digest, "clock": self.now.isoformat(),
            "created_at": self.created_at, "agent_model": DEFAULT_MODEL, "model_fallback": False,
            "manual": self.manual, "agent": self.agent, "summary": summary,
        }

    def save(self) -> dict:
        report = self.report()
        atomic_write(self.path, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        return report

    def record(self, result: dict, *, agent: bool = False) -> None:
        records = self.agent if agent else self.manual
        if len(records) >= len(self.cases) or result["id"] != self.cases[len(records)]["id"]:
            raise ValueError("This attempt does not match the next benchmark scenario.")
        records.append(result)
        try:
            self.save()
        except OSError:
            records.pop()
            raise


def update_assessment(summary: dict, path: Path = ROOT / "docs" / "one_page_note.md") -> bool:
    savings = summary["time_saved_percent"]
    if savings is None:
        return False
    start, end = "<!-- manual-benchmark:start -->", "<!-- manual-benchmark:end -->"
    note = path.read_text(encoding="utf-8")
    before, marker, remainder = note.partition(start)
    _, closing, after = remainder.partition(end)
    if not marker or not closing:
        raise ValueError("Assessment note is missing the manual benchmark markers.")
    n = summary["case_count"]
    condition = " with a walkthrough" if summary.get("manual_guided") else ""
    measured = (
        f"The paired {n}-scenario benchmark took {summary['manual_total_seconds']:.1f} seconds manually{condition} and "
        f"{summary['agent_total_seconds']:.1f} seconds with the agent "
        f"({summary['manual_average_seconds']:.1f} and {summary['agent_average_seconds']:.1f} seconds per task). "
        f"Time saved was {savings:.1f}%. Verified accuracy was {summary['manual_passed']}/{n} for the operator "
        f"and {summary['agent_passed']}/{n} for the agent. The totals include failed attempts."
    )
    atomic_write(path, f"{before}{start}\n{measured}\n{end}{after}")
    return True
