from datetime import datetime

from agent.provider import Call, ModelTurn
from database.db import connect
from database.seed import seed
from evaluation.run_eval import load_dataset, run_case, summarize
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
