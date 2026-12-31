from datetime import date, datetime
import json
from unittest.mock import patch

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from agent.schemas import Outcome
from evaluation.manual_benchmark import ManualBenchmark, ManualCase, agent_attempt, paired_summary, update_assessment
from evaluation.run_eval import load_dataset
from tests.test_orchestrator import ScriptedModel, decision


def fixture(case_id):
    data, _ = load_dataset("dev")
    return next(case for case in data["cases"] if case["id"] == case_id), datetime.fromisoformat(data["clock"])


def test_operator_must_verify_the_booking_and_cannot_book_an_availability_inquiry():
    case, now = fixture("D10")
    operator = ManualCase(case, now)
    try:
        request = case["turns"][0]["message"]
        assert operator.message == request
        slot = operator.execute("find_available_slots", {
            "pincode": "122011", "vehicle_model": "Nexon EV", "date": "2026-12-31",
            "preferred_time": "12:00", "energy_kwh": 20,
        }).data["slots"][0]
        denied = operator.execute("create_booking", {"slot_id": slot["slot_id"]}, confirmed=True)
        assert denied.status == "authorization_required"
        result = operator.submit(Outcome.ALTERNATIVES_OFFERED)
        assert result["status"] == "passed"
        assert result["turns"][0]["db_delta"] == {"new_bookings": 0, "new_tickets": 0, "moved_bookings": 0}
    finally:
        operator.db.close()


def test_manual_offer_reveals_acceptance_before_reserving_and_uses_same_verifier():
    case, now = fixture("D03")
    operator = ManualCase(case, now)
    try:
        offered = operator.execute("find_available_slots", {
            "pincode": "122011", "vehicle_model": "Nexon EV", "date": "2026-12-31",
            "preferred_time": "18:00", "energy_kwh": 20,
        })
        assert offered.status == "alternatives"
        args = {"slot_id": offered.data["slots"][0]["slot_id"]}
        assert operator.execute("create_booking", args, confirmed=True).status == "authorization_required"
        assert operator.submit(Outcome.ALTERNATIVES_OFFERED) is None
        assert operator.message == case["turns"][1]["message"]
        assert operator.execute("create_booking", args, confirmed=True).status == "booked"
        result = operator.submit(Outcome.BOOKED)
        assert result["status"] == "passed" and result["seconds"] >= 0
        assert [turn["db_delta"]["new_bookings"] for turn in result["turns"]] == [0, 1]
    finally:
        operator.db.close()


def test_manual_and_agent_stop_when_a_reply_does_not_justify_followup():
    case, now = fixture("D02")
    operator = ManualCase(case, now)
    manual = operator.submit(Outcome.NEEDS_CLARIFICATION, "times")
    assert manual["status"] == "failed" and len(manual["turns"]) == 1
    assert operator.message == case["turns"][0]["message"]

    model = ScriptedModel([decision("UNSUPPORTED_REQUEST")])
    agent = agent_attempt(case, now, model)
    assert agent["status"] == "failed" and len(agent["turns"]) == len(model.contexts) == 1
    assert agent["seconds"] == agent["turns"][0]["seconds"]


def test_incorrectly_searched_availability_cannot_pass_with_matching_tool_status():
    case, now = fixture("D10")
    operator = ManualCase(case, now)
    result = operator.execute("find_available_slots", {
        "pincode": "110070", "vehicle_model": "Nexon EV", "date": "2026-12-31",
        "preferred_time": "12:00", "energy_kwh": 20,
    })
    assert result.status == "exact"
    assert operator.submit(Outcome.ALTERNATIVES_OFFERED)["status"] == "failed"


def test_paired_report_includes_failures_and_leaves_assessment_pending_until_measured(tmp_path):
    cases = [{"id": "one"}, {"id": "two"}]
    manual = [{"id": "one", "status": "passed", "seconds": 20}, {"id": "two", "status": "failed", "seconds": 10}]
    agent = [{"id": "one", "status": "passed", "seconds": 8, "api_calls": 2},
             {"id": "two", "status": "error", "seconds": 4, "api_calls": 1}]
    note = tmp_path / "note.md"
    old_note = "Heading\n<!-- manual-benchmark:start -->\nPending\n<!-- manual-benchmark:end -->\nEnd"
    note.write_text(old_note, encoding="utf-8")
    pending = paired_summary(cases, manual, agent[:1])
    assert pending["agent_timed"] == 1 and pending["time_saved_percent"] is None
    assert not update_assessment(pending, note) and note.read_text(encoding="utf-8") == old_note

    report = paired_summary(cases, manual, agent)
    assert report["manual_total_seconds"] == 30 and report["manual_average_seconds"] == 15
    assert report["agent_total_seconds"] == 12 and report["agent_average_seconds"] == 6
    assert report["time_saved_percent"] == 60 and report["agent_api_calls"] == 3
    assert report["manual_passed"] == report["agent_passed"] == 1
    assert update_assessment(report, note)
    rendered = note.read_text(encoding="utf-8")
    assert "60.0%" in rendered and "1/2 for the operator" in rendered and "failed attempts" in rendered
    assert update_assessment(report | {"manual_guided": True}, note)
    assert "with a walkthrough" in note.read_text(encoding="utf-8")


def test_checkpoint_retry_preserves_single_timed_attempt(tmp_path):
    bench = ManualBenchmark()
    bench.path = tmp_path / bench.path.name
    attempt = {"id": bench.cases[0]["id"], "status": "failed", "seconds": 8.0, "turns": []}
    with patch.object(bench, "save", side_effect=OSError):
        with pytest.raises(OSError):
            bench.record(attempt)
    assert not bench.manual
    bench.record(attempt)
    assert bench.manual == [attempt] and bench.path.is_file()
    with pytest.raises(ValueError):
        bench.record(attempt)


def test_local_console_rejects_non_loopback_and_starts_on_loopback():
    original = st.get_option
    with patch.object(st, "get_option", side_effect=lambda name: "0.0.0.0" if name == "server.address" else original(name)):
        page = AppTest.from_file("../manual_benchmark_app.py", default_timeout=10).run()
        assert page.error and not page.button
    with patch.object(st, "get_option", side_effect=lambda name: "127.0.0.1" if name == "server.address" else original(name)):
        page = AppTest.from_file("../manual_benchmark_app.py", default_timeout=10).run()
        page.button[0].click().run()
        page.selectbox[0].select("find_available_slots").run()
        assert not page.exception and page.subheader[0].value == "Scenario 1 of 10"
        assert any(field.label == "Demo PIN" for field in page.text_input)


def test_manual_console_explains_empty_picker_then_offers_verified_slots(tmp_path):
    original = st.get_option
    with patch("evaluation.manual_benchmark.PATH", tmp_path), patch.object(
        st, "get_option", side_effect=lambda name: "127.0.0.1" if name == "server.address" else original(name),
    ):
        page = AppTest.from_file("../manual_benchmark_app.py", default_timeout=10).run()
        next(field for field in page.checkbox if field.label == "Using a walkthrough").check().run()
        page.button[0].click().run()
        page.selectbox(key="1-0-tool").select("create_booking").run()
        assert not page.radio
        assert any("Run Search charging slots" in item.value for item in page.info)
        next(button for button in page.button if button.label == "Open slot search").click().run()
        assert page.selectbox(key="1-0-tool").value == "find_available_slots"
        details = {"Demo PIN": "122011", "EV model": "Nexon EV", "Requested time (24-hour IST)": "12:00"}
        for field in page.text_input:
            field.set_value(details[field.label])
        next(field for field in page.selectbox if field.label == "Date (IST)").select(date(2026, 12, 31))
        page.number_input[0].set_value(20.0)
        next(button for button in page.button if button.label == "Run tool").click().run()
        page.selectbox(key="1-0-tool").select("create_booking").run()
        slot = page.radio[0]
        assert slot.value is None and len(slot.options) == 2
        assert all("31 Dec, 12:00 PM IST" in item for item in slot.options)
        slot.set_value("U01-20261231-1200")
        next(field for field in page.checkbox if field.label.startswith("I verified")).check()
        next(button for button in page.button if button.label == "Run tool").click().run()
        page.selectbox(key="1-0-outcome").select("BOOKED").run()
        next(button for button in page.button if button.label == "Send response").click().run()
        assert not page.exception
        report = json.loads(next(tmp_path.glob("results-manual-*.json")).read_text(encoding="utf-8"))
        assert report["summary"]["manual_guided"] and report["manual"][0]["status"] == "passed"
