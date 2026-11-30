"""Per-request latency logging (app/core/timing.py): one summary per request, with every stage it went through."""
import re

import pytest
from loguru import logger

from app.core import timing
from app.llm.base import LLMResult, ToolCall

from tests.test_tools import _post, client, providers  # noqa: F401 - fixtures


@pytest.fixture
def logs():
    lines: list[str] = []
    sink = logger.add(lambda m: lines.append(f"{m.record['extra'].get('req', '-')} {m.record['message']}"), level="INFO")
    yield lines
    logger.remove(sink)


def _summary(lines):
    [line] = [x for x in lines if " timing req=" in x or x.split(" ", 1)[1].startswith("timing req=")]
    return line


def test_a_tool_round_is_broken_down_by_stage(client, providers, logs):  # noqa: F811
    providers["claude"].script = [
        LLMResult("", "tool_calls", 100, 10, [ToolCall("t1", "Validate_Appointment", {"proposed_time": "Tuesday at 2pm"})]),
        LLMResult("Tuesday at 2PM works!", "stop", 150, 20),
    ]
    assert _post(client, agent="scheduling").status_code == 200
    line = _summary(logs)
    req = re.search(r"timing req=(\w+)", line).group(1)
    assert "agent=scheduling" in line and re.search(r"total=\d+\.\d\ds", line)
    assert "| prompt " in line and "| tooling " in line
    assert re.search(r"model#1 scheduling claude \d+\.\d\ds input=100 output=10 tool_calls tools=1", line)
    assert re.search(r"tool Validate_Appointment \d+\.\d\ds ok", line)
    assert re.search(r"model#2 scheduling claude \d+\.\d\ds input=150 output=20 stop", line)
    assert "tool_calls=1" in line.splitlines()[0]  # header: tool calls in the request
    assert "|| " in line and "model " in line.split("|| ")[1] and "other " in line
    # every line the request wrote carries its id
    assert all(x.startswith(req + " ") for x in logs if "tool Validate_Appointment ok=" in x)


def test_a_reroute_shows_both_agents(client, providers, logs):  # noqa: F811
    providers["claude"].script = [LLMResult("<NOOP>", "stop", 10, 1), LLMResult("What's the mileage?", "stop", 10, 5)]
    _post(client, agent="inventory", use_tools=False, messages=[{"role": "user", "content": "What's my 2018 Camry worth?"}])
    line = _summary(logs)
    assert "outcome=rerouted" in line
    assert "reroute inventory->value_data_collection (<NOOP>)" in line
    assert line.index("model#1 inventory") < line.index("| reroute") < line.index("model#2 value_data_collection")


def test_errors_are_still_summarised(client, providers, logs):  # noqa: F811
    from app.llm.base import LLMError
    providers["claude"].error = LLMError("down", 400, retryable=False, code="invalid_request")
    _post(client, agent="general")
    line = _summary(logs)
    assert "error=invalid_request" in line and re.search(r"model#1 general claude \d+\.\d\ds error invalid_request", line)


def test_streaming_records_the_first_chunk(client, providers, logs):  # noqa: F811
    with client.stream("POST", "/v1/chat/completions", json={
        "model": "claude", "agent": "general", "use_tools": False, "stream": True,
        "messages": [{"role": "user", "content": "hello"}],
    }) as res:
        list(res.iter_lines())
    line = _summary(logs)
    assert "stream=yes" in line and "first_chunk=" in line
    assert re.search(r"model#1 general claude \d+\.\d\ds input=10 output=5 stop streamed", line)


def test_spans_are_free_without_a_request():
    with timing.span("anything") as info:
        info["x"] = 1
    timing.mark("nothing")
    assert timing.current() is None
