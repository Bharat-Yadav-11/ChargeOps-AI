import pytest

from agent.provider import ModelError
from agent.schemas import Outcome
from tests.test_orchestrator import SESSION, calls, decision, sandbox, start


def escalation(reason):
    return "escalate_to_human", {
        "reason": reason, "priority": "normal", "request_summary": "Synthetic request for review",
    }


@pytest.mark.parametrize(("pin", "vehicle", "denial"), [
    ("122011", "Pioneer X3", "unsupported_vehicle"),
    ("560001", "Nexon EV", "unsupported_zone"),
])
def test_verified_eligibility_denial_cannot_open_an_exception_ticket(sandbox, pin, vehicle, denial):
    agent, state = start(sandbox, calls(
        ("check_serviceability", {"pincode": pin, "vehicle_model": vehicle}),
        escalation("exceptional_request"),
    ), decision("UNSUPPORTED_REQUEST"))
    reply = agent.run(state, f"Please reserve a charge for my {vehicle} at demo PIN {pin}.")
    assert reply.outcome == Outcome.UNSUPPORTED_REQUEST
    assert [entry.result.status for entry in reply.activity] == [denial, "escalation_not_applicable"]
    assert agent.tools.session_records(SESSION)[1] == []


def test_denied_lookup_remains_unsupported_if_followup_generation_fails(sandbox):
    agent, state = start(sandbox, calls(("get_booking", {"booking_id": "CO-SEED-005"}),
                                        escalation("technical_fault")), ModelError("provider_unavailable"))
    reply = agent.run(state, "Show me demo booking CO-SEED-005.")
    assert reply.outcome == Outcome.UNSUPPORTED_REQUEST
    assert [entry.result.status for entry in reply.activity] == ["booking_not_found", "escalation_not_applicable"]
    assert "CO-SEED-005" not in reply.text
    assert agent.tools.session_records(SESSION)[1] == []


@pytest.mark.parametrize("message", [
    "Please cancel the charging appointment CO-DEMO-001.",
    "Could you call off my reservation?",
    "I need to void this demo booking.",
])
def test_cancellation_is_answered_before_the_model_can_open_a_ticket(sandbox, message):
    agent, state = start(sandbox, calls(escalation("exceptional_request")))
    before = agent.tools.session_records(SESSION)
    reply = agent.run(state, message)
    assert reply.outcome == Outcome.UNSUPPORTED_REQUEST
    assert "Cancellation" in reply.text
    assert agent.model.contexts == []
    assert reply.activity == ()
    assert agent.tools.session_records(SESSION) == before


def test_separately_reported_fault_can_escalate_after_coverage_denial(sandbox):
    agent, state = start(sandbox, calls(
        ("check_serviceability", {"pincode": "560001", "vehicle_model": "Nexon EV"}),
        escalation("technical_fault"),
    ))
    reply = agent.run(state, "Can my Nexon EV charge in 560001? The demo charging connector is damaged.")
    assert reply.outcome == Outcome.ESCALATED
    assert reply.data["reason"] == "technical_fault"
    assert agent.tools.session_records(SESSION)[1] == [reply.data]


def test_cancellation_does_not_mask_a_payment_dispute(sandbox):
    agent, state = start(sandbox, calls(escalation("payment_dispute")))
    reply = agent.run(state, "Cancel my booking CO-DEMO-001. I was charged twice for it.")
    assert reply.outcome == Outcome.ESCALATED
    assert reply.data["reason"] == "payment_dispute"
    assert agent.tools.session_records(SESSION)[0][0]["status"] == "confirmed"


def test_emergency_takes_precedence_over_a_cancellation_request(sandbox):
    agent, state = start(sandbox, calls(escalation("exceptional_request")))
    reply = agent.run(state, "Cancel my booking, the charger is smoking.")
    assert reply.outcome == Outcome.ESCALATED
    assert reply.data["reason"] == "emergency"
    assert reply.data["priority"] == "urgent"


def test_an_exception_without_a_policy_denial_can_still_escalate(sandbox):
    agent, state = start(sandbox, calls(escalation("exceptional_request")))
    reply = agent.run(state, "I need an operator to coordinate a charging plan for our demo fleet.")
    assert reply.outcome == Outcome.ESCALATED
    assert reply.data["reason"] == "exceptional_request"
