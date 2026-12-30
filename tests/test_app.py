from streamlit.testing.v1 import AppTest

from database.seed import DEMO_BOOKING_ID


def test_sandbox_displays_disabled_config_and_resets_only_its_state(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "your_api_key")
    page = AppTest.from_file("../app.py").run()
    assert not page.exception
    assert page.title[0].value == "ChargeOps AI"
    assert page.chat_input[0].disabled
    assert page.dataframe[0].value.iloc[0]["booking_id"] == DEMO_BOOKING_ID
    first = page.session_state.conversation
    first.turns = 3
    other = AppTest.from_file("../app.py").run()
    next(button for button in page.button if button.label == "Reset demo data").click().run()
    assert not page.exception
    assert page.session_state.conversation.session_id != first.session_id
    assert page.session_state.conversation.turns == 3
    assert other.session_state.conversation.session_id != page.session_state.conversation.session_id
    assert not other.exception
