"""Reply shape per channel (app/services/channel_format.py): SMS flat, email a standard email body."""
import json

import pytest

from app.llm.base import LLMResult
from app.services.channel_format import channel_of, email_body, format_reply, sms_flat

from tests.test_tools import _post, client, providers  # noqa: F401 - fixtures


# ---- SMS: flat ---------------------------------------------------------------------------------------------------


def test_sms_is_one_plain_line():
    assert sms_flat("Call sales at **301-890-6100**.") == "Call sales at 301-890-6100."
    assert sms_flat("We have:\n- 2025 CX-50\n- 2025 CX-90\nWant a link?") == "We have: 2025 CX-50. 2025 CX-90. Want a link?"
    assert sms_flat("## Hours\nMon-Fri 9am-8pm") == "Hours. Mon-Fri 9am-8pm"
    assert sms_flat("See [our stock](https://example.com/cx50)") == "See our stock: https://example.com/cx50"
    assert sms_flat("Hey Tony! How can I help?") == "Hey Tony! How can I help?"  # already flat: unchanged


# ---- email: standard body ----------------------------------------------------------------------------------------


def test_email_has_greeting_paragraphs_and_signature():
    body = email_body("Thanks for reaching out.\n\nWe're open 9am-8pm today. Want to stop by?", "Tony", "Koons Mazda")
    assert body == ("Hi Tony,\n\nThanks for reaching out.\n\nWe're open 9am-8pm today. Want to stop by?"
                    "\n\nBest regards,\nKoons Mazda")


def test_email_drops_the_models_own_greeting_and_signoff():
    text = "Hi Tony,\n\nYour CX-5 appraisal takes about 20 minutes.\n\nBest regards,\nBlake\nKoons Mazda"
    assert email_body(text, "Tony", "Koons Mazda") == (
        "Hi Tony,\n\nYour CX-5 appraisal takes about 20 minutes.\n\nBest regards,\nKoons Mazda")


def test_email_without_names_still_has_both_ends_and_no_markdown():
    assert email_body("**Yes**, we service all makes.") == "Hi there,\n\nYes, we service all makes.\n\nBest regards,\nThe team"


def test_sms_and_email_differ_and_noop_is_never_formatted():
    reply = "We have 3 in stock.\nWant me to send a link?"
    sms, email = format_reply(reply, "sms"), format_reply(reply, "email", "Toni", "Koons Mazda")
    assert sms == "We have 3 in stock. Want me to send a link?" and "\n" not in sms
    assert email.startswith("Hi Toni,\n\n") and email.endswith("\n\nBest regards,\nKoons Mazda")
    assert format_reply("<NOOP>", "email", "Toni", "Koons Mazda") == "<NOOP>"
    assert format_reply("", "sms") == ""


def test_channel_defaults():
    assert channel_of(None, "+15551234567", None) == "sms"
    assert channel_of(None, None, "a@b.com") == "email"
    assert channel_of(None, "+15551234567", "a@b.com") == "sms"
    assert channel_of("email", "+15551234567", "a@b.com") == "email"


# ---- the endpoint ------------------------------------------------------------------------------------------------


def test_sms_reply_from_the_endpoint_is_flat(client, providers):  # noqa: F811
    providers["claude"].script = [LLMResult("Sure!\n- Monday 9am\n- Tuesday 2pm\nWhich works?", "stop", 1, 1)]
    data = _post(client, agent="scheduling", use_tools=False).json()
    assert data["choices"][0]["message"]["content"] == "Sure! Monday 9am. Tuesday 2pm. Which works?"
    assert data["channel"] == "sms"
    assert "CHANNEL: EMAIL" not in providers["claude"].requests[0].messages[0]["content"]


def test_email_reply_from_the_endpoint_is_an_email_body(client, providers):  # noqa: F811
    providers["claude"].script = [LLMResult("Happy to help.\n\nWhat's the current mileage?", "stop", 1, 1)]
    data = _post(client, agent="value_data_collection", use_tools=False, channel="email").json()
    assert data["channel"] == "email"
    assert data["choices"][0]["message"]["content"] == (
        "Hi there,\n\nHappy to help.\n\nWhat's the current mileage?\n\nBest regards,\nThe team")
    system = providers["claude"].requests[0].messages[0]["content"]
    assert "CHANNEL: EMAIL" in system and system.index("RUNTIME CONTEXT") < system.index("CHANNEL: EMAIL")


def test_email_noop_stays_noop(client, providers):  # noqa: F811
    providers["claude"].script = [LLMResult("<NOOP>", "stop", 1, 1)]
    data = _post(client, agent="general", use_tools=False, channel="email", reroute_noop=False,
                 messages=[{"role": "user", "content": "thanks!"}]).json()
    assert data["choices"][0]["message"]["content"] == "<NOOP>"


def test_email_stream_is_sent_whole_and_formatted(client, providers):  # noqa: F811
    providers["claude"].script = [LLMResult("We're open until 8pm.", "stop", 1, 1)]
    body = _post(client, agent="general", use_tools=False, channel="email", stream=True).text
    pieces = [json.loads(line[6:])["choices"][0]["delta"].get("content", "")
              for line in body.splitlines() if line.startswith("data: {") and '"choices"' in line]
    assert "".join(pieces) == "Hi there,\n\nWe're open until 8pm.\n\nBest regards,\nThe team"
    assert sum(1 for p in pieces if p) == 1  # one chunk, not token by token


@pytest.mark.parametrize("keys", [
    {"channel": "email", "sms_thread_key": "+15551234567"},
    {"channel": "sms", "email_thread_key": "a@b.com"},
])
def test_store_channel_must_match_the_thread_key(client, keys):  # noqa: F811
    response = _post(client, tenant_id="00000000-0000-0000-0000-000000000001", store=True, **keys)
    assert response.status_code == 422
