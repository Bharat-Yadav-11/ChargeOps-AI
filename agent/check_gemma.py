"""Opt-in native tool compatibility check for the configured free-tier Gemini project."""

import os

from agent.orchestrator import parse_decision
from agent.provider import GEMMA_FALLBACK, Gemini, Model, ModelError
from agent.schemas import Outcome, ToolContext
from agent.tools import BookingTools
from database.db import connect, now_india
from database.seed import DEMO_BOOKING_ID, seed


def verify_tool_round_trip(model: Model) -> None:
    now = now_india()
    owner = "tool-compatibility-check"
    session = model.start({
        "now_ist": now.isoformat(),
        "customer_message": f"Show the details for my demo booking {DEMO_BOOKING_ID}.",
    })
    proposal = session.generate(15)
    if len(proposal.calls) != 1 or proposal.calls[0].name != "get_booking":
        raise ValueError("The model did not issue the expected read-only native tool call.")
    db = connect()
    try:
        seed(db, now, owner)
        tools = BookingTools(db)
        call = proposal.calls[0]
        result = tools.execute(call.name, call.arguments, ToolContext(owner, "gemma-check", now))
        if result.status != "booking_found":
            raise ValueError("The model supplied unusable lookup arguments.")
        session.respond(proposal.calls, [result.as_dict()])
        answer = session.generate(15)
        if answer.calls or parse_decision(answer.text).outcome != Outcome.BOOKING_FOUND:
            raise ValueError("The model did not complete the native tool exchange with a valid decision.")
    finally:
        db.close()


def main() -> int:
    try:
        verify_tool_round_trip(Gemini(os.getenv("GEMINI_API_KEY", ""), GEMMA_FALLBACK))
    except ModelError as error:
        print(f"Gemma remains unverified for this project. Provider status {error.kind}.")
        return 1
    except ValueError:
        print("Gemma remains unverified. Check the existing key and native tool-call compatibility.")
        return 1
    print("Gemma native tools verified. Set LLM_GEMMA_TOOL_VERIFIED=true to enable routing to it.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
