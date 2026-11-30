"""
Per-request latency breakdown, logged once per chat completion.

A `Timeline` lives in a context variable for the duration of one request. Code anywhere on the request's path records
what it spends with `span("name", **info)` (an async-or-sync context manager) or `mark("name", **info)` (an event
with no duration); without an active timeline both do nothing, so tests and scripts are unaffected. At the end
`Timeline.summary()` renders one line:

    timing req=7c1e2a total=45.21s agent=scheduling outcome=rerouted
      | gate 0.11s | prompt 0.84s (db 0.21s, records 0.58s) | tooling 0.00s
      | model#1 scheduling gpt-oss:20b 30.12s in=26,104 out=712 stop | tool Validate_Appointment 0.00s ok
      | reroute scheduling->value_data_collection | model#2 value_data_collection gpt-oss:20b 12.40s ...
      | store 0.15s
      || model 42.52s, tools 0.00s, prompt 0.84s, gate 0.11s, store 0.15s, other 1.59s

The request id is also put on every log line of the request (see app/core/logging.py), so the summary and the lines
that led to it can be read together. Requests slower than SLOW_REQUEST_S log at WARNING.
"""
import contextvars
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

SLOW_REQUEST_S = 30.0
# Top-level stages summed at the end of the line; anything not covered is "other".
_STAGE_GROUPS = {"model": "model", "tool": "tools", "prompt": "prompt", "gate": "gate", "store": "store"}

_current: contextvars.ContextVar[Optional["Timeline"]] = contextvars.ContextVar("timeline", default=None)


@dataclass
class Span:
    name: str
    seconds: Optional[float]  # None for a mark
    info: dict[str, Any] = field(default_factory=dict)
    depth: int = 0  # spans nested inside another span (prompt -> db, records) render in its brackets


@dataclass
class Timeline:
    request_id: str = field(default_factory=lambda: secrets.token_hex(3))
    started: float = field(default_factory=time.perf_counter)
    spans: list[Span] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)
    _depth: int = 0
    _models: int = 0

    def elapsed(self) -> float:
        return time.perf_counter() - self.started

    def summary(self) -> str:
        total = self.elapsed()
        head = [f"timing req={self.request_id}", f"total={total:.2f}s"]
        head += [f"{k}={v}" for k, v in self.info.items() if v not in (None, "")]
        parts: list[str] = []
        for i, s in enumerate(self.spans):
            if s.depth:
                continue
            text = _render(s)
            children = [_render(c) for c in self._children(i)]
            parts.append(text + (f" ({', '.join(children)})" if children else ""))
        groups: dict[str, float] = {}
        for s in self.spans:
            if s.seconds is not None and s.depth == 0:
                key = _STAGE_GROUPS.get(s.name.split(":")[0].split("#")[0], "")
                if key:
                    groups[key] = groups.get(key, 0.0) + s.seconds
        accounted = sum(groups.values())
        tail = ", ".join(f"{k} {v:.2f}s" for k, v in groups.items())
        tail += f"{', ' if tail else ''}other {max(total - accounted, 0.0):.2f}s"
        return " ".join(head) + ("\n  | " + "\n  | ".join(parts) if parts else "") + f"\n  || {tail}"

    def _children(self, index: int) -> list[Span]:
        out: list[Span] = []
        for s in self.spans[index + 1:]:
            if s.depth == 0:
                break
            out.append(s)
        return out


_IDENTITY = ("agent", "model")


def _render(s: Span) -> str:
    """name, who (agent, model), how long, then the details: `model#1 scheduling gpt-oss:20b 30.12s input=26,104 ...`."""
    shown = {k: v for k, v in s.info.items() if v not in (None, "", False) or k == "ok"}
    who = [str(shown.pop(k)) for k in _IDENTITY if k in shown]
    took = [f"{s.seconds:.2f}s"] if s.seconds is not None else []
    return " ".join([s.name.replace(":", " "), *who, *took, *(_fmt(k, v) for k, v in shown.items())])


def _fmt(key: str, value: Any) -> str:
    if key == "ok":
        return "ok" if value else "FAILED"
    if key in ("agent", "model", "finish", "detail"):
        return str(value)
    if isinstance(value, int):
        return f"{key}={value:,}"
    return f"{key}={value}"


def start(**info: Any) -> tuple[Timeline, contextvars.Token]:
    timeline = Timeline(info=dict(info))
    return timeline, _current.set(timeline)


def finish(token: contextvars.Token) -> None:
    _current.reset(token)


def current() -> Optional[Timeline]:
    return _current.get()


@contextmanager
def span(name: str, **info: Any) -> Iterator[dict[str, Any]]:
    """Time a stage. The yielded dict can be filled in while the stage runs (tokens, ok, ...)."""
    timeline = _current.get()
    if timeline is None:
        yield info
        return
    record = Span(name, None, info, timeline._depth)
    timeline.spans.append(record)
    timeline._depth += 1
    started = time.perf_counter()
    try:
        yield info
    finally:
        timeline._depth -= 1
        record.seconds = time.perf_counter() - started


def mark(name: str, **info: Any) -> None:
    timeline = _current.get()
    if timeline is not None:
        timeline.spans.append(Span(name, None, info, timeline._depth))


def note(**info: Any) -> None:
    """Facts about the whole request shown in the summary's first line (agent, outcome, ...)."""
    timeline = _current.get()
    if timeline is not None:
        timeline.info.update({k: v for k, v in info.items() if v is not None})


def next_model_label() -> str:
    timeline = _current.get()
    if timeline is None:
        return "model"
    timeline._models += 1
    return f"model#{timeline._models}"


def record(name: str, seconds: float, **info: Any) -> None:
    """A stage timed by the caller (e.g. a streamed model call, which yields while it runs)."""
    timeline = _current.get()
    if timeline is not None:
        timeline.spans.append(Span(name, seconds, info, timeline._depth))
