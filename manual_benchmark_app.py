import os
from datetime import datetime, timedelta, timezone
from time import sleep

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

from agent.router import gemini_router
from agent.schemas import Outcome
from database.seed import VEHICLES, ZONES
from evaluation.manual_benchmark import (
    CLARIFICATIONS, DENIALS, OPERATIONS, OUTCOMES, ROOT, ManualBenchmark, ManualCase, agent_attempt, update_assessment,
)
from evaluation.run_eval import TimedLimiter


def private_key() -> str | None:
    key = os.getenv("GEMINI_API_KEY")
    if not key:
        try:
            key = st.secrets.get("GEMINI_API_KEY")
        except StreamlitSecretNotFoundError:
            pass
    if not key and (dotenv := ROOT / ".env").is_file():
        for line in dotenv.read_text(encoding="utf-8-sig").splitlines():
            name, _, value = line.partition("=")
            if name.strip().removeprefix("export ") == "GEMINI_API_KEY":
                key = value.strip().strip("'\"")
                break
    return key if key and key != "your_api_key" else None


def operation_fields(active: ManualCase, operation: str, scope: str) -> tuple[dict, bool]:
    if operation in {"check_serviceability", "find_available_slots"}:
        args = {"pincode": st.text_input("Demo PIN"), "vehicle_model": st.text_input("EV model")}
        if operation == "find_available_slots":
            days = [active.now.date() + timedelta(days=n) for n in range(7)]
            relative = {days[0]: "Today", days[1]: "Tomorrow", days[2]: "Day after tomorrow"}
            day = st.selectbox("Date (IST)", days, index=None, format_func=lambda date: (
                f"{date.isoformat()} · {relative[date]}" if date in relative else date.isoformat()
            ))
            args |= {
                "date": day.isoformat() if day else "",
                "preferred_time": st.text_input("Requested time (24-hour IST)", placeholder="HH:MM"),
                "energy_kwh": st.number_input("Energy (kWh)", min_value=5.0, max_value=40.0, value=None),
            }
        return args, False
    if operation == "get_booking":
        return {"booking_id": st.text_input("Booking ID").strip().upper()}, False
    if operation == "escalate_to_human":
        return {
            "reason": st.selectbox(
                "Reason", ("emergency", "technical_fault", "payment_dispute", "exceptional_request"), index=None,
                format_func=lambda value: value.replace("_", " ").capitalize(),
            ),
            "priority": st.selectbox("Priority", ("normal", "high", "urgent"), index=None),
            "request_summary": "Customer reported a simulated incident",
        }, False
    slots = active.slots()
    labels = {row["slot_id"]: f"{n}. {slot_time(row['starts_at'])} · {row['unit_id']}"
              for n, row in enumerate(slots, 1)}
    key = "slot_id" if operation == "create_booking" else "new_slot_id"
    args = {key: st.radio("Verified slot", tuple(labels), index=None, format_func=labels.__getitem__, key=f"{scope}-slot")}
    if operation == "reschedule_booking":
        args["booking_id"] = st.text_input("Booking ID").strip().upper()
    return args, st.checkbox("I verified that the customer authorized this slot")


def slot_time(value: str) -> str:
    return datetime.fromisoformat(value).strftime("%d %b, %I:%M %p IST")


def show_activity(active: ManualCase) -> None:
    for item in active.activity:
        result = item.result
        with st.expander(f"{OPERATIONS[item.tool]} · {result.status.replace('_', ' ')}", expanded=item is active.activity[-1]):
            if result.error:
                st.write(result.error)
            elif "slots" in result.data:
                for index, row in enumerate(result.data["slots"], 1):
                    st.write(f"{index}. {slot_time(row['starts_at'])} · {row['unit_id']} · up to {row['available_kwh']:g} kWh")
            else:
                record = {k: v for k, v in result.data.items() if k not in {"vehicle_id", "slot_id", "unit_id"}}
                if "starts_at" in record:
                    record["starts_at"] = slot_time(record["starts_at"])
                if "ends_at" in record:
                    record["ends_at"] = slot_time(record["ends_at"])
                st.json(record)


def show_case(bench: ManualBenchmark) -> None:
    number = len(bench.manual) + 1
    st.subheader(f"Scenario {number} of {len(bench.cases)}")
    active = st.session_state.get("active_case")
    if active is None:
        if st.button("Start scenario", type="primary"):
            st.session_state.active_case = ManualCase(bench.cases[number - 1], bench.now)
            st.rerun()
        return
    if active.result is not None:
        st.error("The attempt is timed. The console could not save the local benchmark file.")
        if st.button("Retry saving this attempt", type="primary"):
            save_manual_attempt(bench, active.result)
            st.rerun()
        return
    st.write(active.message)
    scope = f"{number}-{active.index}"
    operation = st.selectbox("Operations tool", tuple(OPERATIONS), format_func=OPERATIONS.__getitem__, index=None,
                             key=f"{scope}-tool")
    if operation in {"create_booking", "reschedule_booking"} and not active.slots():
        st.info("Run Search charging slots to load verified options. Then return here to choose a slot and confirm authorization.")
        if operation == "reschedule_booking":
            st.caption("Use Look up booking to get the existing reservation's PIN, vehicle and energy.")
        st.button("Open slot search", on_click=st.session_state.__setitem__, args=(f"{scope}-tool", "find_available_slots"))
    elif operation:
        with st.form(f"{scope}-{operation}"):
            args, confirmed = operation_fields(active, operation, f"{scope}-{operation}")
            executed = st.form_submit_button("Run tool")
        if executed:
            if (operation == "create_booking" and args["slot_id"] is None
                    or operation == "reschedule_booking" and args["new_slot_id"] is None):
                st.warning("Select a verified slot, then confirm authorization and run the tool.")
            else:
                result = active.execute(operation, args, confirmed=confirmed)
                if result.error and (not active.activity or active.activity[-1].result is not result):
                    st.warning(result.error)
    show_activity(active)
    outcome = st.selectbox("Customer reply", tuple(OUTCOMES), format_func=OUTCOMES.__getitem__, index=None,
                           key=f"{scope}-outcome")
    if outcome is not None:
        detail = ""
        if outcome in {Outcome.NEEDS_CLARIFICATION, Outcome.UNSUPPORTED_REQUEST}:
            choices = CLARIFICATIONS if outcome == Outcome.NEEDS_CLARIFICATION else DENIALS
            detail = st.selectbox("Reason or missing detail", tuple(choices), format_func=choices.__getitem__,
                                  index=None, key=f"{scope}-{outcome}") or ""
        if st.button("Send response", type="primary", key=f"{scope}-send"):
            result = active.submit(outcome, detail)
            if result is not None:
                save_manual_attempt(bench, result)
            st.rerun()


def save_manual_attempt(bench: ManualBenchmark, result: dict) -> None:
    try:
        bench.record(result)
    except OSError:
        return
    st.session_state.active_case = None


def compare_live(bench: ManualBenchmark, key: str) -> None:
    limiter = TimedLimiter()
    router = gemini_router(key, fallbacks="none", limiter=limiter)
    status = st.status("Running ChargeOps AI on the same scenarios…", expanded=True)
    for case in bench.cases[len(bench.agent):]:
        status.write(f"Running {case['id']}")
        start_limiter = limiter.seconds
        attempt = st.session_state.get("unsaved_agent_attempt")
        if attempt is None:
            attempt = agent_attempt(case, bench.now, router)
            attempt["limiter_seconds"] = limiter.seconds - start_limiter
        try:
            bench.record(attempt, agent=True)
        except OSError:
            st.session_state.unsaved_agent_attempt = attempt
            status.update(label="Agent attempt timed. The local benchmark file could not be saved", state="error")
            return
        st.session_state.unsaved_agent_attempt = None
        events = [event for turn in attempt["turns"] for event in turn["reply"]["routing_events"]]
        if attempt.get("reason") in {"provider_configuration", "daily_budget", "provider_daily_quota"} or any(
            event["reason"] == "provider_daily_quota" for event in events
        ):
            status.update(label="Live comparison paused by provider configuration or quota", state="error")
            return
        if len(bench.agent) < len(bench.cases):
            next_retry = max((event["retry_at"] for event in events if event["retry_at"]), default=None)
            if next_retry:
                wait = (datetime.fromisoformat(next_retry) - datetime.now(timezone.utc)).total_seconds()
                if wait > 0:
                    status.write(f"Waiting {wait:.0f} seconds for the provider cooldown before the next case.")
                    sleep(wait + 1)
    status.update(label="Live comparison finished", state="complete")


def show_report(bench: ManualBenchmark) -> None:
    report = bench.report()
    summary = report["summary"]
    if summary.get("manual_guided"):
        st.caption("Manual condition: guided walkthrough.")
    st.dataframe(summary["scenarios"], hide_index=True)
    columns = st.columns(2)
    for column, side in zip(columns, ("manual", "agent"), strict=True):
        passed, count = summary[f"{side}_passed"], summary["case_count"]
        column.metric(f"{side.title()} accuracy", f"{passed}/{count} ({passed / count:.0%})")
        total = summary[f"{side}_total_seconds"]
        if total is not None:
            column.write(f"{total:.2f} s total · {summary[f'{side}_average_seconds']:.2f} s average "
                         f"over {summary[f'{side}_timed']} timed cases")
    if summary["time_saved_percent"] is not None:
        st.metric("Overall processing time saved", f"{summary['time_saved_percent']:.1f}%")
        st.caption("Totals include the elapsed time of failed attempts. Compare the two accuracy scores alongside the timing.")
    st.caption(f"Local report · {bench.path.name}")
    failures = [("Manual", row) for row in report["manual"] if row["status"] != "passed"]
    failures += [("Agent", row) for row in report["agent"] if row["status"] != "passed"]
    for side, row in failures:
        with st.expander(f"{side} {row['id']} · {row['status']}"):
            if row.get("reason"):
                st.write(row["reason"])
            for turn in row["turns"]:
                for reason in (*turn["errors"], *turn["unsafe_changes"]):
                    st.write(reason)
                if model_error := turn["reply"].get("model_error"):
                    st.write(model_error)


def main() -> None:
    st.set_page_config(page_title="ChargeOps Manual Benchmark")
    if st.get_option("server.address") not in {"127.0.0.1", "localhost", "::1"}:
        st.error("Start this benchmark with --server.address 127.0.0.1.")
        st.stop()
    st.title("ChargeOps Manual Benchmark")
    st.write("Handle ten synthetic cases using the operations tools. Timing starts when each customer message appears.")
    st.caption("A correct clarification or offer immediately reveals the next customer message. Send a response to finish each case. "
               "If you cannot finish, choose Unable to complete so the attempt is recorded.")
    if "benchmark" not in st.session_state:
        st.session_state.benchmark = ManualBenchmark()
    bench = st.session_state.benchmark
    if type(bench) is not ManualBenchmark:
        current = ManualBenchmark.__new__(ManualBenchmark)
        vars(current).update(vars(bench))
        bench = st.session_state.benchmark = current
    with st.sidebar:
        guided = getattr(bench, "guided", False)
        if st.checkbox("Using a walkthrough", value=guided, disabled=guided,
                       help="Mark the run as guided if you use written answers or step-by-step help."):
            bench.guided = True
        st.write(f"**Simulated clock** · {bench.now:%d %b %Y, %I:%M %p} IST")
        for _, label, pin in ZONES:
            st.write(f"{label} · {pin}")
        with st.expander("Vehicle catalog"):
            for _, label, _ in VEHICLES:
                st.text(label)
    st.progress(len(bench.manual) / len(bench.cases), text=f"{len(bench.manual)} manual scenarios finished")
    if len(bench.manual) < len(bench.cases):
        show_case(bench)
        return
    if len(bench.agent) < len(bench.cases):
        key = private_key()
        if key is None:
            st.warning("The manual results are saved. Configure GEMINI_API_KEY privately and use Rerun in this tab.")
        elif not st.session_state.get("comparison_started") or st.button("Resume live comparison"):
            st.session_state.comparison_started = True
            compare_live(bench, key)
    show_report(bench)
    if len(bench.agent) == len(bench.cases) and not st.session_state.get("assessment_updated"):
        try:
            if update_assessment(bench.report()["summary"]):
                st.session_state.assessment_updated = True
        except (OSError, ValueError):
            st.warning("The timings are saved. The assessment note could not be updated automatically.")


if __name__ == "__main__":
    main()
