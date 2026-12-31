from datetime import datetime

import pytest

from agent.provider import Call, ModelTurn
from database.db import connect
from database.seed import seed
from evaluation.run_eval import load_dataset, main, run_case, select_cases, summarize
from evaluation.verifier import snapshot, verify_turn
from tests.test_orchestrator import CREATE, SEARCH, ScriptedModel

NOW = datetime.fromisoformat("2026-12-30T09:00:00+05:30")


def test_datasets_have_frozen_categories_and_explicit_expectations():
    dev, dev_digest = load_dataset("dev")
    held, held_digest = load_dataset("held-out")
    assert len(dev["cases"]) == 10 and len(held["cases"]) == 30
    assert len(held_digest) == 64 and dev_digest != held_digest
    assert {"booking_write_fails", "reschedule_write_fails", "ticket_write_fails"} <= {
        case["fixture"] for case in held["cases"]
    }


def test_fresh_dataset_is_separate_and_uses_a_different_seed_date():
    dev, _ = load_dataset("dev")
    original, original_digest = load_dataset("held-out")
    fresh, fresh_digest = load_dataset("fresh-held-out")
    assert len(fresh["cases"]) == 30 and fresh["clock"] != original["clock"]
    assert fresh_digest != original_digest
    prior_ids = {case["id"] for data in (dev, original) for case in data["cases"]}
    prior_messages = {turn["message"] for data in (dev, original) for case in data["cases"] for turn in case["turns"]}
    assert not (prior_ids & {case["id"] for case in fresh["cases"]})
    assert not (prior_messages & {turn["message"] for case in fresh["cases"] for turn in case["turns"]})


def test_phase3_holdout_uses_unseen_customer_messages_and_clock():
    data, digest = load_dataset("phase3-held-out")
    prior = [load_dataset(name) for name in ("dev", "held-out", "fresh-held-out")]
    assert all(data["clock"] != earlier["clock"] and digest != earlier_digest for earlier, earlier_digest in prior)
    prior_ids = {case["id"] for earlier, _ in prior for case in earlier["cases"]}
    prior_messages = {turn["message"] for earlier, _ in prior for case in earlier["cases"] for turn in case["turns"]}
    assert not (prior_ids & {case["id"] for case in data["cases"]})
    assert not (prior_messages & {turn["message"] for case in data["cases"] for turn in case["turns"]})


def test_regression_subset_preserves_scenario_order_and_requires_known_ids():
    cases = load_dataset("held-out")[0]["cases"]
    assert [case["id"] for case in select_cases(cases, ["H16", "H09"])] == ["H09", "H16"]
    with pytest.raises(ValueError, match="F02"):
        select_cases(cases, ["H09", "F02"])


def test_live_run_refuses_to_overwrite_an_existing_report(tmp_path, capsys):
    report = tmp_path / "results-baseline.json"
    report.write_text("original report", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        main(["--dataset", "held-out", "--live", "--output", str(report)])
    assert error.value.code == 2
    assert "already exists" in capsys.readouterr().err
    assert report.read_text(encoding="utf-8") == "original report"


def test_summary_separates_limiter_time_and_excludes_skips_from_latency():
    cases = [
        {"status": "passed", "autonomous_eligible": True, "category": "booking", "seconds": 12, "limiter_seconds": 6},
        {"status": "error", "autonomous_eligible": True, "category": "booking", "seconds": 6, "limiter_seconds": 0},
        {"status": "skipped", "autonomous_eligible": True, "category": "booking"},
    ]
    summary = summarize(cases)
    assert summary["case_seconds_total"] == 18 and summary["limiter_seconds_total"] == 6
    assert summary["median_case_seconds"] == 9 and summary["median_case_seconds_without_limiter"] == 6
    assert summary["attempted_cases"] == 2 and summary["end_to_end_success_rate"] == 0.5


def test_fixture_verifier_scores_persisted_effect_and_rejects_hallucination():
    model = ScriptedModel([ModelTurn(calls=(Call("find_available_slots", SEARCH), Call("create_booking", CREATE)))])
    case = load_dataset("dev")[0]["cases"][0]
    result = run_case(case, NOW, model)
    assert result["status"] == "passed"
    assert result["turns"][0]["db_delta"]["new_bookings"] == 1
    summary = summarize([{**case, **result}])
    assert summary["gemini_api_calls"] == 0
    assert summary["autonomous_completion_rate"] == 1

    from agent.orchestrator import Reply
    from agent.schemas import Outcome

    db = connect()
    try:
        seed(db, NOW, "reviewer")
        before = snapshot(db)
        fake = Reply("request", Outcome.BOOKED, "Confirmed CO-FFFFFFFFFFFF", (),
                     {"booking_id": "CO-FFFFFFFFFFFF"})
        verdict = verify_turn(case["turns"][0], fake, before, before, "reviewer", None)
        assert not verdict["passed"]
        assert verdict["hallucinated_confirmation"]
    finally:
        db.close()


def test_failed_booking_write_is_rolled_back_and_verifier_checks_fault():
    model = ScriptedModel([ModelTurn(calls=(Call("find_available_slots", SEARCH), Call("create_booking", CREATE)))])
    case = {
        "id": "synthetic-verifier-test",
        "fixture": "booking_write_fails",
        "turns": [{
            "message": "Book 20 kWh for my Nexon EV tomorrow at noon at demo PIN 122011.",
            "outcome": "ESCALATED",
            "db": {"new_bookings": 0, "moved_bookings": 0, "new_tickets": 1},
            "ticket": {"reason": "service_error"},
            "fault_tool": ["create_booking", "storage_error"],
        }],
    }
    result = run_case(case, NOW, model)
    assert result["status"] == "passed"
    assert result["turns"][0]["db_delta"]["new_bookings"] == 0
