from dataclasses import fields
from datetime import datetime
import os
from uuid import uuid4

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

from agent.guardrails import scrub
from agent.orchestrator import Agent
from agent.provider import DEFAULT_MODEL
from agent.router import DEFAULT_COOLDOWN, ModelRouter, gemini_router
from agent.schemas import TicketResolutionGrant, ToolContext
from agent.state import Conversation
from agent.tools import BookingTools
from database.db import INDIA, connect, initialize_escalations, now_india
from database.seed import seed

st.set_page_config(page_title="ChargeOps AI", layout="centered")

EXAMPLES = {
    "Book a charge": "Please book 20 kWh for my Tata Nexon EV tomorrow at noon at demo PIN 122011.",
    "Clarify a request": "Book 20 kWh for my MG Comet EV tomorrow at 4 PM.",
    "Offer alternatives": "Please book 20 kWh for my Nexon EV tomorrow at 6 PM at demo PIN 122011.",
    "Reschedule": "Move booking CO-DEMO-001 to tomorrow at 4 PM.",
    "Escalate a fault": "The demo charging connector is damaged and charging stopped. Can an operator take a look?",
}


def config_value(name: str, default: str = "") -> str:
    if os.getenv(name):
        return os.environ[name]
    try:
        return st.secrets.get(name, default)
    except StreamlitSecretNotFoundError:
        return default


def reset_demo() -> None:
    old = st.session_state.get("conversation")
    old_tools = st.session_state.get("tools")
    if old_tools is not None:
        old_tools.db.close()
    state = Conversation(
        uuid4().hex, turns=old.turns if old else 0, api_calls=old.api_calls if old else 0,
    )
    db = connect()
    now = now_india()
    seed(db, now, state.session_id)
    st.session_state.update(conversation=state, tools=BookingTools(db), transcript=[], seed_date=now.date())


@st.cache_resource(show_spinner=False)
def model_client(api_key: str, model_id: str, fallbacks: str | None, cooldown: str, gemma_verified: bool) -> ModelRouter:
    try:
        seconds = float(cooldown)
    except ValueError:
        raise ValueError("LLM_COOLDOWN_SECONDS must be a positive number.") from None
    return gemini_router(api_key, model_id, fallbacks, seconds, gemma_verified=gemma_verified)


def display_activity(reply) -> None:
    with st.expander("Tool activity"):
        st.caption(f"Request {reply.request_id} · {len(reply.activity)} tool calls · {reply.api_calls} Gemini API calls")
        if reply.model_error:
            st.caption(f"Service status · {reply.model_error}")
        for event in getattr(reply, "routing_events", ()):
            label = event.kind.replace("_", " ").title()
            models = event.model or "Model router"
            if event.target_model:
                models += f" → {event.target_model}"
            reason = f" · {event.reason.replace('_', ' ')}" if event.reason else ""
            retry_at = f" · eligible after {event.retry_at}" if event.retry_at else ""
            st.caption(f"{label} · {models}{reason}{retry_at}")
        for entry in reply.activity:
            st.write(entry.tool, entry.result.status, f"{entry.milliseconds:.1f} ms")
            details = {"input": entry.arguments, "output": entry.result.as_dict(),
                       "authorization": entry.authorization}
            if entry.proposed_schedule:
                details["model_proposed_schedule"] = entry.proposed_schedule
            st.json(details, expanded=False)


def display_ist(timestamp: str) -> str:
    value = datetime.fromisoformat(timestamp).astimezone(INDIA)
    clock = value.strftime("%I:%M %p").lstrip("0")
    return f"{value:%d %b %Y}, {clock} IST"


def display_reply(reply) -> None:
    st.badge(reply.outcome.value.replace("_", " ").title())
    st.write(reply.text)
    active_model = getattr(reply, "active_model", None)
    if active_model:
        st.caption(f"Model · {active_model}")
    if reply.activity or reply.model_error or getattr(reply, "routing_events", ()):
        display_activity(reply)


if "conversation" not in st.session_state:
    reset_demo()
else:
    retained = st.session_state.conversation
    if type(retained) is not Conversation:
        values = vars(retained)
        st.session_state.conversation = Conversation(
            **{field.name: values[field.name] for field in fields(Conversation) if field.name in values},
        )
    retained_tools = st.session_state.tools
    if type(retained_tools) is not BookingTools:
        with retained_tools.lock:
            initialize_escalations(retained_tools.db)
            st.session_state.tools = BookingTools(retained_tools.db, retained_tools.new_id)

st.title("ChargeOps AI")
st.caption("Simulated EV charging operations for review. Use demo details only. Bookings and tickets stay in this session.")
credential = config_value("GEMINI_API_KEY")
provider = None
if credential and credential != "your_api_key":
    try:
        provider = model_client(
            credential, config_value("LLM_MODEL", DEFAULT_MODEL),
            config_value("LLM_FALLBACK_MODELS") or None,
            config_value("LLM_COOLDOWN_SECONDS", str(DEFAULT_COOLDOWN)),
            str(config_value("LLM_GEMMA_TOOL_VERIFIED", "false")).strip().lower() == "true",
        )
    except ValueError as exc:
        st.error(str(exc))
else:
    st.info("Gemini is not configured on this server. An operator can set GEMINI_API_KEY in the environment or Streamlit secrets.")
ready = provider is not None

with st.sidebar:
    st.header("Try a request")
    if provider is not None:
        st.caption("Model priority · " + " → ".join(model.name for model in provider.models))
    st.caption("Pick an example or type your own. For the clarification example, follow up with PIN 122011. For alternatives, select a numbered option.")
    selected = None
    for label, message in EXAMPLES.items():
        if st.button(label, width="stretch", disabled=not ready):
            selected = message
    st.button("Reset demo data", on_click=reset_demo, width="stretch")
    if st.session_state.seed_date != now_india().date():
        st.caption("Reset to refresh the seven-day schedule for the current date.")

for user_text, reply in st.session_state.transcript:
    with st.chat_message("user"):
        st.text(user_text)
    with st.chat_message("assistant"):
        display_reply(reply)

typed = st.chat_input("Ask about a demo booking or escalation ticket", max_chars=800, disabled=not ready)
message = typed or selected
if message and provider is not None:
    with st.chat_message("user"):
        st.text(scrub(message))
    with st.chat_message("assistant"):
        with st.spinner("Checking the charging request"):
            reply = Agent(st.session_state.tools, provider).run(st.session_state.conversation, message)
        display_reply(reply)
    st.session_state.transcript.append((scrub(message), reply))

tools = st.session_state.tools
owner = st.session_state.conversation.session_id
bookings, tickets = tools.session_records(owner)
with st.expander("Current demo bookings", expanded=True):
    st.dataframe(
        [{"booking_id": item["booking_id"], "vehicle_model": item["vehicle_model"], "pincode": item["pincode"],
          "starts_at": display_ist(item["starts_at"]), "energy_kwh": item["energy_kwh"], "status": item["status"]}
         for item in bookings],
        width="stretch", hide_index=True,
    )
with st.expander("Simulated operator review"):
    st.caption("This separate control acts as the operator for your demo session.")
    pending_ids = [item["ticket_id"] for item in tickets if item["status"] == "pending_review"]
    if pending_ids:
        with st.form("operator_ticket_review"):
            selected_ticket = st.selectbox("Ticket pending review", pending_ids)
            confirmed = st.checkbox("I completed this simulated ticket review")
            closed = st.form_submit_button("Close reviewed ticket")
        if closed and confirmed and selected_ticket in pending_ids:
            context = ToolContext(owner, uuid4().hex, now_india(),
                                  ticket_resolution=TicketResolutionGrant(selected_ticket, "operator_close"))
            result = tools.execute("resolve_escalation_ticket", {"ticket_id": selected_ticket}, context)
            if result.status == "ticket_resolved":
                st.success(f"{selected_ticket} resolved by the simulated operator.")
                tickets = tools.tickets_for_session(owner)
            else:
                st.error(result.error or "The demo could not close this ticket.")
        elif closed:
            st.warning("Confirm that you completed the simulated review before closing the ticket.")
    else:
        st.caption("There are no tickets pending review in this session.")

with st.expander("Simulated escalation tickets"):
    if tickets:
        st.dataframe(tickets, width="stretch", hide_index=True)
    else:
        st.caption("No tickets in this session.")
