import pytest

from agent.schemas import Outcome, ToolContext
from tests.test_orchestrator import CREATE, NOW, SEARCH, SESSION, calls, sandbox, start


@pytest.mark.parametrize(("supplied", "canonical"), [
    ("Kona Electric", "Hyundai Kona Electric"),
    ("  HYUNDAI  KONA-ELECTRIC  ", "Hyundai Kona Electric"),
    ("  iOnIq-5 ", "Hyundai Ioniq 5"),
    ("Atto–3", "BYD Atto 3"),
    ("Ｎｅｘｏｎ　ＥＶ", "Tata Nexon EV"),
])
def test_catalog_matches_whole_normalized_aliases(sandbox, supplied, canonical):
    tools, _ = sandbox
    result = tools.execute("check_serviceability", {"pincode": "122011", "vehicle_model": supplied},
                           ToolContext(SESSION, "alias-check", NOW))
    assert result.status == "supported"
    assert result.data["vehicle_model"] == canonical


@pytest.mark.parametrize("supplied", ["Kona Electric Plus", "Atto", "Nissan Leaf"])
def test_unsupported_names_do_not_become_eligible(sandbox, supplied):
    tools, _ = sandbox
    result = tools.execute("check_serviceability", {"pincode": "122011", "vehicle_model": supplied},
                           ToolContext(SESSION, "unsupported-vehicle", NOW))
    assert result.status == "unsupported_vehicle"


def test_ambiguous_normalized_alias_fails_closed(sandbox):
    tools, _ = sandbox
    tools.db.execute("INSERT INTO vehicle_aliases VALUES (?, ?)", ("kona-electric", "ioniq5"))
    result = tools.execute("check_serviceability", {"pincode": "122011", "vehicle_model": "Kona Electric"},
                           ToolContext(SESSION, "ambiguous-alias", NOW))
    assert result.status == "unsupported_vehicle"


def test_unbranded_model_is_consistent_in_evidence_search_and_write(sandbox):
    model = "Kona Electric"
    search = SEARCH | {"vehicle_model": model}
    create = CREATE | {"vehicle_model": model}
    agent, state = start(sandbox, calls(
        ("check_serviceability", {"pincode": "122011", "vehicle_model": model}),
        ("find_available_slots", search), ("create_booking", create),
    ))
    reply = agent.run(state, "Reserve my Kona Electric for 20 kWh tomorrow at noon in Demo Sector 57.")
    assert reply.outcome == Outcome.BOOKED
    assert reply.data["vehicle_model"] == "Hyundai Kona Electric"
    assert reply.activity[-1].authorization == "exact"
    assert reply.data in agent.tools.session_records(SESSION)[0]
    assert agent.model.contexts[0]["customer_evidence"]["vehicle_models"] == ["Hyundai Kona Electric"]
