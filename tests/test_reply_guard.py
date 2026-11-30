"""Reply checks for models that slip out of the tool protocol (app/services/reply_guard.py): a 'none' reasoning effort
raised for tool requests, tool calls written as text run for real, and unbacked hand-off claims asked again, then
removed."""
import json
from types import SimpleNamespace

import pytest

from app.llm.base import LLMRequest, LLMResult, ToolCall, ToolSpec
from app.llm.model_manager import ModelManager
from app.llm.settings import AgentConfig
from app.services.reply_guard import text_tool_calls, unevidenced_claim, without_claims

from tests.test_tools import ScriptedProvider, _post, client, providers  # noqa: F401 - fixtures

ESCALATE_OK = SimpleNamespace(name="Escalate_To_Human", ok=True, error=None)
ESCALATE_REFUSED = SimpleNamespace(name="Escalate_To_Human", ok=False, error="protected_close_uses_suppression")


# ---- 1. reasoning floor for tool requests ---------------------------------------------------------------------


def _manager(**model) -> tuple[ModelManager, dict]:
    made = {}

    def factory(settings):
        made[settings.id] = ScriptedProvider(settings)
        return made[settings.id]

    cfg = AgentConfig.model_validate({"models": [{
        "id": "oss", "type": "opensource", "provider": "ollama", "protocol": "openai", "model": "gpt-oss:20b",
        "base_url": "http://localhost:11434/v1", **model,
    }]})
    return ModelManager(cfg, factory), made


TOOL = ToolSpec("Validate_Appointment", "check a time", {"type": "object", "properties": {}})


async def _sent_effort(manager, made, **request) -> str:
    await manager.complete(LLMRequest(messages=[{"role": "user", "content": "hi"}], **request), "oss")
    return made["oss"].requests[-1].reasoning_effort


async def test_none_reasoning_is_raised_when_tools_are_offered():
    manager, made = _manager(tool_reasoning_effort="low")
    assert await _sent_effort(manager, made, tools=[TOOL], reasoning_effort="none") == "low"
    assert await _sent_effort(manager, made, tools=[], reasoning_effort="none") == "none"  # no tools: unchanged
    assert await _sent_effort(manager, made, tools=[TOOL], reasoning_effort="high") == "high"  # only 'none' is raised
    assert await _sent_effort(manager, made, tools=[TOOL]) is None  # the model's own default


async def test_none_in_extra_body_is_raised_too_and_unset_floor_changes_nothing():
    manager, made = _manager(tool_reasoning_effort="low", extra_body={"reasoning_effort": "none"})
    assert await _sent_effort(manager, made, tools=[TOOL]) == "low"
    manager, made = _manager()
    assert await _sent_effort(manager, made, tools=[TOOL], reasoning_effort="none") == "none"


# ---- 2. tool calls written as text ----------------------------------------------------------------------------


def test_text_tool_call_shapes():
    offered = ["Escalate_To_Human", "Validate_Appointment"]
    text = '{\n  "name": "Escalate_To_Human",\n  "arguments": {"category": "relay_request"}\n}\nGot it.'
    [call], rest = text_tool_calls(text, offered)
    assert (call.name, call.arguments, rest) == ("Escalate_To_Human", {"category": "relay_request"}, "Got it.")
    [call], rest = text_tool_calls('```json\n{"Escalate_To_Human": {"category": "other"}}\n```', offered)
    assert call.arguments == {"category": "other"} and rest == ""
    [call], _ = text_tool_calls('{"name": "functions.validate_appointment", "arguments": "{\\"proposed_time\\": \\"Tue 2pm\\"}"}', offered)
    assert (call.name, call.arguments) == ("Validate_Appointment", {"proposed_time": "Tue 2pm"})
    [call], _ = text_tool_calls('{"type": "function", "function": {"name": "Escalate_To_Human", "parameters": {}}}', offered)
    assert call.name == "Escalate_To_Human"


def test_json_that_is_not_an_offered_tool_is_left_alone():
    for text in ['{"inventory": {"make": "Toyota"}}', 'Price is {"usd": 5}', "Plain reply.", '{"name": "Search_Inventory", "arguments": {}}']:
        assert text_tool_calls(text, ["Escalate_To_Human"]) == ([], text)


def test_a_text_tool_call_is_run_and_kept_out_of_the_reply(client, providers):  # noqa: F811
    providers["claude"].script = [
        LLMResult('{"name": "Validate_Appointment", "arguments": {"proposed_time": "Tuesday at 2pm"}}\nTuesday works!', "stop", 10, 5),
        LLMResult("Tuesday at 2PM works, see you then!", "stop", 10, 5),
    ]
    data = _post(client, agent="scheduling").json()
    assert data["choices"][0]["message"]["content"] == "Tuesday at 2PM works, see you then!"
    [call] = data["tool_calls"]
    assert call["name"] == "Validate_Appointment" and call["from_text"] is True and call["ok"] is True
    second = providers["claude"].requests[1].messages
    assert second[-2]["role"] == "assistant" and second[-2]["content"] == "" and second[-1]["role"] == "tool"


def test_a_text_tool_call_after_the_last_round_is_only_removed(client, providers):  # noqa: F811
    call = LLMResult("", "tool_calls", 1, 1, [ToolCall("x", "Validate_Appointment", {"proposed_time": "monday 3pm"})])
    providers["claude"].script = [call] * 6 + [
        LLMResult('{"Validate_Appointment": {"proposed_time": "monday 4pm"}}\nMonday works.', "stop", 1, 1)]
    data = _post(client, agent="scheduling").json()
    assert data["choices"][0]["message"]["content"] == "Monday works."
    assert len(data["tool_calls"]) == 6 and not any(c["from_text"] for c in data["tool_calls"])


def test_real_tool_calls_are_reported_as_not_from_text(client, providers):  # noqa: F811
    providers["claude"].script = [
        LLMResult("", "tool_calls", 1, 1, [ToolCall("t1", "Validate_Appointment", {"proposed_time": "Tuesday at 2pm"})]),
        LLMResult("See you Tuesday!", "stop", 1, 1),
    ]
    assert _post(client, agent="scheduling").json()["tool_calls"][0]["from_text"] is False


# ---- 3. unbacked hand-off claims ------------------------------------------------------------------------------


def test_claims_and_non_claims():
    claims = ["Got it, I've flagged it for our team to handle directly.", "Mike will call you shortly.",
              "Someone will reach out shortly.", "I'll have the manager call you.", "I'm flagging it now.",
              "Our sales manager will be in touch today.", "I've let the manager know.", "I've passed this along."]
    fine = ["Our team at (916) 880-6167 can check for you.", "Want me to have someone call you?",
            "Would you like the team to call you?", "Tuesday at 2PM works, see you then!", "Monday will work great.",
            "I'll make sure we stop texting this number.", "Thanks for letting me know.", "We have 2 used RAV4s."]
    assert all(unevidenced_claim(c, []) for c in claims)
    assert not any(unevidenced_claim(f, []) for f in fine)
    assert unevidenced_claim(claims[0], [ESCALATE_OK]) is None  # backed by a successful escalation
    assert unevidenced_claim(claims[0], [ESCALATE_REFUSED])  # a refused escalation backs nothing
    assert without_claims("I've flagged it for the team. You can also call (916) 880-6167.") == "You can also call (916) 880-6167."


def test_an_unbacked_claim_is_asked_again_once(client, providers):  # noqa: F811
    providers["claude"].script = [
        LLMResult("Got it, I've flagged it for our team to handle directly.", "stop", 10, 5),
        LLMResult("Sorry about that. You can reach the dealership directly anytime.", "stop", 10, 5),
    ]
    data = _post(client, agent="scheduling").json()
    assert data["choices"][0]["message"]["content"] == "Sorry about that. You can reach the dealership directly anytime."
    first, second = providers["claude"].requests
    assert "REPLY CHECK" not in first.messages[0]["content"] and "REPLY CHECK" in second.messages[0]["content"]
    assert second.messages[0]["content"].startswith(first.messages[0]["content"])  # cached prefix kept
    assert data["usage"]["total_tokens"] == 30


def test_a_claim_made_again_is_removed(client, providers):  # noqa: F811
    providers["claude"].script = [
        LLMResult("I've flagged it for the team.", "stop", 1, 1),
        LLMResult("Mike will call you shortly. Anything else I can help with?", "stop", 1, 1),
    ]
    data = _post(client, agent="scheduling").json()
    assert data["choices"][0]["message"]["content"] == "Anything else I can help with?"
    assert len(providers["claude"].requests) == 2


def test_a_reply_that_was_only_a_claim_becomes_a_neutral_line(client, providers):  # noqa: F811
    providers["claude"].script = [LLMResult("I've flagged it for the team.", "stop", 1, 1)] * 2
    data = _post(client, agent="scheduling").json()
    assert data["choices"][0]["message"]["content"] == "Thanks for letting me know."


def test_a_claim_is_checked_without_tools_too(client, providers):  # noqa: F811
    # With tools off no escalation can happen, so a hand-off claim is never true: asked again, then removed.
    providers["claude"].script = [LLMResult("I've flagged it for the team.", "stop", 1, 1)] * 2
    data = _post(client, agent="scheduling", use_tools=False).json()
    assert data["choices"][0]["message"]["content"] == "Thanks for letting me know."
    assert len(providers["claude"].requests) == 2
    assert "Do not say anyone was notified" in providers["claude"].requests[1].messages[0]["content"]


# ---- tool names written loosely -------------------------------------------------------------------------------


def test_a_tool_name_in_another_case_runs_the_tool(client, providers):  # noqa: F811
    # The value prompt writes "update_mileage" for Update_mileage; any such spelling runs the real tool.
    providers["claude"].script = [
        LLMResult("", "tool_calls", 1, 1, [ToolCall("t1", "validate_appointment", {"proposed_time": "Tuesday at 2pm"}),
                                           ToolCall("t2", "functions.Validate-Appointment", {"proposed_time": "Tuesday at 3pm"})]),
        LLMResult("See you Tuesday!", "stop", 1, 1),
    ]
    data = _post(client, agent="scheduling").json()
    assert data["tools_used"] == ["Validate_Appointment"]
    assert [c["ok"] for c in data["tool_calls"]] == [True, True]


def test_a_name_that_is_no_offered_tool_is_still_unknown(client, providers):  # noqa: F811
    providers["claude"].script = [
        LLMResult("", "tool_calls", 1, 1, [ToolCall("t1", "validate", {})]),
        LLMResult("Ok.", "stop", 1, 1),
    ]
    [call] = _post(client, agent="scheduling").json()["tool_calls"]
    assert call["ok"] is False and "unknown tool" in call["error"]


# ---- agent addenda --------------------------------------------------------------------------------------------


def test_the_value_agent_gets_its_gateway_addendum(client, providers):  # noqa: F811
    from app.services.agent_prompts import get_agent
    _post(client, agent="value_data_collection", use_tools=False)
    _post(client, agent="scheduling", use_tools=False)
    value, scheduling = (r.messages[0]["content"] for r in providers["claude"].requests)
    agent_text = get_agent("value_data_collection").text
    assert value.startswith(agent_text) and "value-data-collection-notes-v1" in value
    assert value.index("value-data-collection-notes-v1") < value.index("=== RUNTIME CONTEXT ===")
    assert "value-data-collection-notes-v1" not in scheduling
    assert "escalation-tone-v1" in value and "escalation-tone-v1" in scheduling
    assert "closing-wording-v1" in value and "closing-wording-v1" in scheduling


def test_lane_agents_get_their_boundary_addenda(client, providers):  # noqa: F811
    for agent in ("inventory", "scheduling", "value_data_collection", "general"):
        _post(client, agent=agent, use_tools=False)
    inventory, scheduling, value, general = (r.messages[0]["content"] for r in providers["claude"].requests)
    assert "inventory-lane-boundary-v1" in inventory and "scheduling-lane-boundary-v1" in scheduling
    assert "LANE BOUNDARY" in value
    assert not any(m in general for m in ("lane-boundary-v1", "LANE BOUNDARY"))


# ---- A. unbacked booking claims --------------------------------------------------------------------------------

from app.services.reply_guard import unbacked_booking, without_booking_claims  # noqa: E402


def test_booking_claims_and_non_claims():
    claims = ["Your appraisal is scheduled for Friday at 4 pm.", "You're all set for Friday at 3PM!",
              "You're booked for tomorrow at 2.", "I've booked you in for Tuesday at 10.", "I've got you down for Friday at 4.",
              "Your visit is confirmed for Monday.", "Locked in for 4pm Friday!"]
    fine = ["See you Friday at 3!", "Sounds good, see you then!", "Would Friday at 4 work?", "Want me to set that up?",
            "Thanks, have a great day!", "I can get that set up for you - what time works?", "We have 2 RAV4s in stock."]
    assert all(unbacked_booking(c, []) for c in claims)
    assert not any(unbacked_booking(f, []) for f in fine)
    saved = SimpleNamespace(name="Save_Appointment_Notes", ok=True, arguments={"appointment_datetime": "2026-11-27T23:00:00.000Z"})
    note_only = SimpleNamespace(name="Save_Appointment_Notes", ok=True, arguments={"appointment_datetime": None})
    failed = SimpleNamespace(name="Save_Appointment_Notes", ok=False, arguments={"appointment_datetime": "2026-11-27T23:00:00.000Z"})
    assert unbacked_booking(claims[1], [saved]) is None  # backed by a saved appointment
    assert unbacked_booking(claims[1], [note_only]) and unbacked_booking(claims[1], [failed])
    assert without_booking_claims("Got it. Your appraisal is scheduled for Friday at 4 pm. See you then!") == "Got it. See you then!"


def test_an_unbacked_booking_is_asked_again_then_removed(client, providers):  # noqa: F811
    claim = LLMResult("Got it, Artrice. Your appraisal is scheduled for Friday at 4 pm. See you then!", "stop", 1, 1)
    providers["claude"].script = [claim, claim]
    data = _post(client, agent="scheduling", messages=[{"role": "user", "content": "can I come see it tomorrow at 4pm"}]).json()
    assert data["choices"][0]["message"]["content"] == "Got it, Artrice. See you then!"
    first, second = providers["claude"].requests
    assert "no appointment was saved" not in first.messages[0]["content"]
    assert "no appointment was saved" in second.messages[0]["content"]


def test_a_claim_only_reply_becomes_an_honest_question(client, providers):  # noqa: F811
    providers["claude"].script = [LLMResult("You're all set for Friday at 4!", "stop", 1, 1)] * 2
    data = _post(client, agent="scheduling", messages=[{"role": "user", "content": "Friday at 4 works"}]).json()
    assert data["choices"][0]["message"]["content"].startswith("Thanks! I want to make sure that time is open")


def test_a_fixed_reply_after_the_check_is_kept(client, providers):  # noqa: F811
    providers["claude"].script = [LLMResult("You're all set for Friday at 4!", "stop", 1, 1),
                                  LLMResult("Friday at 4 - does 4 PM work, or is earlier better?", "stop", 1, 1)]
    data = _post(client, agent="scheduling", messages=[{"role": "user", "content": "Friday at 4 works"}]).json()
    assert data["choices"][0]["message"]["content"] == "Friday at 4 - does 4 PM work, or is earlier better?"


# ---- tool calls written as text: the shapes gpt-oss produced in the regression runs ---------------------------

from app.tools.registry import AGENT_TOOLS, ALL_TOOLS  # noqa: E402


def _tools(agent):
    return {n: ALL_TOOLS[n] for n in AGENT_TOOLS[agent]}


def _calls(text, agent):
    calls, rest = text_tool_calls(text, _tools(agent))
    return [(c.name, c.arguments) for c in calls], rest


@pytest.mark.parametrize("text,agent,expected", [
    # bare arguments: the one offered tool they fit (regression rows 40, 338, 367)
    ('{"proposed_time":"Saturday, Nov 28 at 11 AM"}', "scheduling",
     [("Validate_Appointment", {"proposed_time": "Saturday, Nov 28 at 11 AM"})]),
    ('{"lead_id":"ce757154","appointment_datetime":null,"note":"Wants to sell."}', "value_data_collection",
     [("Save_Appointment_Notes", {"appointment_datetime": None, "note": "Wants to sell."})]),
    # "function" / "type" as the tool's name; an invented "response" is dropped (rows 70, 142)
    ('{"function":"Save_Appointment_Notes","arguments":{"appointment_datetime":null,"note":"owes $9k"},'
     '"response":"Your notes have been saved."}', "value_data_collection",
     [("Save_Appointment_Notes", {"appointment_datetime": None, "note": "owes $9k"})]),
    ('{"type":"Validate_Appointment","arguments":{"proposed_time":"2026-12-04 20:00"}}', "scheduling",
     [("Validate_Appointment", {"proposed_time": "2026-12-04 20:00"})]),
    # a list, with a loosely spelled name and a stray argument (row 174)
    ('[{"type":"Update_Mileage","arguments":{"vehicle":"Highlander","mileage":180000}},'
     '{"type":"Save_Appointment_Notes","arguments":{"appointment_datetime":null,"note":"180k"}}]', "value_data_collection",
     [("Update_mileage", {"mileage": 180000}), ("Save_Appointment_Notes", {"appointment_datetime": None, "note": "180k"})]),
    # objects back to back, arguments inline under "action" (rows 74, 275)
    ('{"function":"Update_mileage","arguments":{"mileage":180000},"response":"updated"},'
     '{"function":"Save_Appointment_Notes","arguments":{"appointment_datetime":null,"note":"x"},"response":"saved"}',
     "value_data_collection",
     [("Update_mileage", {"mileage": 180000}), ("Save_Appointment_Notes", {"appointment_datetime": None, "note": "x"})]),
    ('{"action":"Save_Appointment_Notes","appointment_datetime":null,"note":"Highlander"}', "value_data_collection",
     [("Save_Appointment_Notes", {"appointment_datetime": None, "note": "Highlander"})]),
])
def test_regression_shapes_become_real_calls(text, agent, expected):
    calls, rest = _calls(text, agent)
    assert calls == expected and rest == ""


def test_reply_text_beside_the_calls_is_kept():
    # rows 67, 166, 266: {"message"|"text": ..., ...calls}
    calls, rest = _calls('{"text":"What year is it?","calls":[{"type":"Save_Appointment_Notes","arguments":'
                         '{"appointment_datetime":null,"note":"n"}},{"type":"Ask_Mileage","arguments":{}}]}',
                         "value_data_collection")
    assert calls == [("Save_Appointment_Notes", {"appointment_datetime": None, "note": "n"})] and rest == "What year is it?"
    calls, rest = _calls('{"message":"Sure - what is the mileage?","appointment_notes":{"appointment_datetime":null,'
                         '"note":"just selling"}}', "value_data_collection")
    assert calls == [("Save_Appointment_Notes", {"appointment_datetime": None, "note": "just selling"})]
    assert rest == "Sure - what is the mileage?"
    assert _calls('{"action":"message","message":"Could you share the year?"}', "value_data_collection") == (
        [], "Could you share the year?")
    calls, rest = _calls('Thanks!\n```json\n[{"type":"Save_Appointment_Notes","arguments":{"note":"x"}}]\n```',
                         "value_data_collection")
    assert calls == [("Save_Appointment_Notes", {"note": "x"})] and rest == "Thanks!"


@pytest.mark.parametrize("text,agent", [
    # an echoed tool result: its "message" is an instruction to the model, never reply text (row 325)
    ('{"ok": true, "category": "value_request", "message": "Do not claim notification."}', "inventory"),
    # a tool this agent was not offered (row 137: Suppress_Lead on inventory), or one that does not exist
    ('{"reason":"declined","suppression_category":"repeat_decline"}', "inventory"),
    ('{"type":"Ask_Mileage","arguments":{"vehicle":"Highlander"}}', "value_data_collection"),
    # an invented record (row 340), and arguments that fit several tools
    ('{"lead_id":"x","inbound_message":"yes","type":"appointment"}', "scheduling"),
    ('{"reason":"wants a person"}', "scheduling"),
    # ordinary replies
    ("We have 2 used RAV4s from $27,800.", "inventory"),
    ("Price is {about} $5k", "inventory"),
])
def test_left_alone(text, agent):
    assert _calls(text, agent) == ([], text)


def test_a_bare_argument_call_runs_through_the_api(client, providers):  # noqa: F811
    providers["claude"].script = [
        LLMResult('{"proposed_time":"Tuesday at 2pm"}', "stop", 1, 1),
        LLMResult("Tuesday at 2PM works - want me to lock it in?", "stop", 1, 1),
    ]
    data = _post(client, agent="scheduling").json()
    assert data["choices"][0]["message"]["content"] == "Tuesday at 2PM works - want me to lock it in?"
    [call] = data["tool_calls"]
    assert call["name"] == "Validate_Appointment" and call["from_text"] is True
    assert call["arguments"] == {"proposed_time": "Tuesday at 2pm"}


# ---- B. JSON never reaches the customer ------------------------------------------------------------------------
# Real replies from the 2026-11-30 regression run (agent_regression_tests rows 63, 85, 142, 209, 273, ...).

from app.services.reply_guard import NO_TEXT_FALLBACK, json_free  # noqa: E402

WRAPPED = ('{\n  "text": "Got it, thanks for letting me know. What\'s the current mileage?",\n  "calls": [\n    '
           '{"type": "Ask_Mileage", "arguments": {"vehicle": "Highlander"}}\n  ]\n}')
CALL_THEN_TEXT = ('{"type":"Escalate_To_Human","arguments":{"reason":"worst service ever","category":"complaint",'
                  '"urgency":"high"}}\nSorry to hear you had a bad experience. You can reach us at 301-890-6100.')
DATA = ('{"name":"Gerald Collins","address":"3379 Long Street, New York, NY, 10013","requested_time":"Monday 12:00 PM",'
        '"phone":"","email":"gcollinsesq@yahoo.com"}')
INVENTED_RESULT = ('{"ok": true, "category": "relay_request", "urgency": "high", "named_person": null, "message": '
                   '"Sure, I\'ve forwarded your request to a team member who will contact you shortly."}')
ECHOED_RESULT = ('{"statusCode": 200, "body": [{"lead_id":"ce757154","note":"Customer updated mileage to 180,000 '
                 'miles."}],"dry_run":true}')
MILEAGE_TEXT = "Got it, thanks for letting me know. What's the current mileage?"


def test_json_free_keeps_only_customer_text():
    assert json_free(WRAPPED) == (MILEAGE_TEXT, True)
    assert json_free(CALL_THEN_TEXT) == ("Sorry to hear you had a bad experience. You can reach us at 301-890-6100.", True)
    assert json_free("```json\n" + WRAPPED + "\n```") == (MILEAGE_TEXT, True)
    assert json_free('{"response": "See you Tuesday!"}') == ("See you Tuesday!", True)
    # No customer text: plain data, and tool results (their "message" is for the model and claims an unbacked hand-off).
    for no_text in (DATA, INVENTED_RESULT, ECHOED_RESULT, '[{"type": "Ask_Mileage"}]'):
        assert json_free(no_text) == ("", True)


def test_json_free_leaves_ordinary_text_alone():
    for text in ("We're open 9am-8pm. Want to stop by?", "<NOOP>", "Price is {call for details}", "[1] option",
                 "Use code {} at checkout", "Got it :) see you then"):
        assert json_free(text) == (text, False)


def test_a_json_wrapped_reply_sends_its_text_with_tools_off(client, providers):  # noqa: F811
    providers["claude"].script = [LLMResult(WRAPPED, "stop", 1, 1)]
    data = _post(client, agent="value_data_collection", use_tools=False).json()
    assert data["choices"][0]["message"]["content"] == MILEAGE_TEXT
    assert len(providers["claude"].requests) == 1


def test_a_tool_call_written_with_tools_off_is_dropped_and_its_text_kept(client, providers):  # noqa: F811
    providers["claude"].script = [LLMResult(CALL_THEN_TEXT, "stop", 1, 1)]
    data = _post(client, agent="service_trade_reply", use_tools=False).json()
    assert data["choices"][0]["message"]["content"] == "Sorry to hear you had a bad experience. You can reach us at 301-890-6100."
    assert data["tools_used"] == []


@pytest.mark.parametrize("use_tools", [True, False])
def test_a_reply_that_is_only_data_is_asked_again_as_plain_text(client, providers, use_tools):  # noqa: F811
    providers["claude"].script = [LLMResult(DATA, "stop", 1, 1), LLMResult("Sure! What time works for you?", "stop", 1, 1)]
    data = _post(client, agent="scheduling", use_tools=use_tools).json()
    assert data["choices"][0]["message"]["content"] == "Sure! What time works for you?"
    first, second = providers["claude"].requests
    assert "not a text message to the customer" in second.messages[0]["content"]
    assert second.messages[0]["content"].startswith(first.messages[0]["content"])  # cached prefix kept


@pytest.mark.parametrize("reply", [INVENTED_RESULT, ECHOED_RESULT])
def test_a_reply_that_stays_json_gets_the_neutral_fallback(client, providers, reply):  # noqa: F811
    providers["claude"].script = [LLMResult(reply, "stop", 1, 1)] * 2
    response = _post(client, agent="general", use_tools=False)
    assert response.status_code == 200
    content = response.json()["choices"][0]["message"]["content"]
    assert content.startswith(NO_TEXT_FALLBACK) and "{" not in content
    assert len(providers["claude"].requests) == 2


def test_only_tool_calls_with_tools_off_is_no_longer_an_error(client, providers):  # noqa: F811
    # Was a 502 "kept calling tools without answering" (18 rows of the 2026-11-30 run, all with use_tools=false).
    calls_only = LLMResult("", "tool_calls", 1, 1, [ToolCall("t1", "Search_Inventory", {"model": "CX-50"})])
    providers["claude"].script = [calls_only, LLMResult("Let me check on the CX-50 for you - new or used?", "stop", 1, 1)]
    response = _post(client, agent="inventory", use_tools=False)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"] == "Let me check on the CX-50 for you - new or used?"
    assert "No tools are available" in providers["claude"].requests[1].messages[0]["content"]

    providers["claude"].script = [calls_only, calls_only]
    response = _post(client, agent="inventory", use_tools=False)
    assert response.status_code == 200
    assert response.json()["choices"][0]["message"]["content"].startswith(NO_TEXT_FALLBACK)


def test_a_streamed_json_reply_is_held_back_and_cleaned(client, providers):  # noqa: F811
    from app.llm.base import StreamDone

    async def stream(request):
        providers["claude"].requests.append(request)
        for piece in (WRAPPED[:20], WRAPPED[20:]):
            yield piece
        yield StreamDone("stop", 1, 1)

    providers["claude"].stream = stream
    body = _post(client, agent="value_data_collection", use_tools=False, stream=True).text
    text = "".join(json.loads(line[6:])["choices"][0]["delta"].get("content", "")
                   for line in body.splitlines() if line.startswith("data: {") and '"choices"' in line)
    assert text == MILEAGE_TEXT
