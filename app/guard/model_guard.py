"""
The model guard: a safety model reads the customer's message after the opt-out gate and before any agent runs, when the
request sets `is_guard_apply` and names a `guard_model` (one of ai-agent-config `guard_models`).

* Input: only the customer's own text (the messages since our last reply). No system prompt, no history, no tools.
* Models: Llama Guard 3 (one call, "unsafe\\nS1,S10") and Granite Guardian (one yes/no call per criterion, in
  parallel). The family is told from the model name.
* Verdict -> action (severities in app/guard/taxonomy.py):
    safe                      -> "allow": the turn goes on to the agents as before
    unsafe, critical or high  -> "block": the lead is opted out, the turn logged to leads_block, the reply <NOOP>
    unsafe, medium or low     -> "noop":  logged to leads_block, the reply <NOOP>, the lead is not blocked
* Graceful: a guard model that errors, times out or answers something unreadable never fails the reply. The verdict
  is "error" and the turn goes on to the agents (fail open), logged as a warning.

This module only decides. Writing (leads_block, the opt-out) is app/guard/store.py; app/services/chat_service.py
calls both and turns a non-"allow" verdict into a <NOOP> answer.
"""
import asyncio
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional

from loguru import logger

from app.guard.taxonomy import (
    BLOCKING, CATEGORIES, GRANITE_CRITERIA, LLAMA_GUARD_CODES, severity_of, worst,
)
from app.llm.base import LLMError, LLMRequest, LLMProvider
from app.llm.model_manager import ModelManager, build_provider
from app.llm.settings import AgentConfig, ModelConfig

LLAMA_GUARD, GRANITE = "llama_guard", "granite_guardian"


def guard_kind(model: ModelConfig) -> Optional[str]:
    """The guard model family, from its names; None when the gateway does not know how to read it."""
    name = f"{model.id} {model.model}".lower()
    if "llama-guard" in name or "llama_guard" in name or "llamaguard" in name:
        return LLAMA_GUARD
    if "guardian" in name:
        return GRANITE
    return None


@dataclass
class Finding:
    category: str
    severity: str
    label: str
    source: str  # the model's own code or criterion: "S1", "violence"


@dataclass
class GuardVerdict:
    status: str  # safe | unsafe | error
    model: str
    action: str = "allow"  # allow | noop | block
    severity: str = ""
    findings: list[Finding] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)  # what each guard call returned, for leads_block
    latency_ms: int = 0
    error: Optional[str] = None

    @property
    def reason(self) -> str:
        """leads_block.block_reason / the opt-out reason: 'guard:<category>(<severity>)[, ...]'."""
        return "guard:" + ", ".join(f"{f.category}({f.severity})" for f in self.findings)

    def info(self) -> dict[str, Any]:
        return {
            "status": self.status, "model": self.model, "action": self.action, "severity": self.severity or None,
            "categories": [asdict(f) for f in self.findings], "latency_ms": self.latency_ms, "error": self.error,
        }


class ModelGuard:
    def __init__(self, config: AgentConfig,
                 provider_factory: Callable[[ModelConfig], LLMProvider] = build_provider) -> None:
        self.settings = config.guard
        self.models = {m.id: m for m in config.guard_models}
        # Its own manager over guard_models: per-model timeout, retries and fallbacks, separate from the agents' models.
        self.manager = (
            ModelManager(config.model_copy(update={"models": list(config.guard_models)}), provider_factory)
            if config.guard_models else None
        )
        self._no_reasoning: set[str] = set()  # models that answered "does not support thinking"

    # ---- which model ------------------------------------------------------------------------------------------

    def listing(self) -> list[dict[str, Any]]:
        return [{"id": m.id, "provider": m.provider, "model": m.model, "kind": guard_kind(m),
                 "supported": guard_kind(m) is not None} for m in self.models.values()]

    def resolve(self, model_id: Optional[str]) -> ModelConfig:
        """The guard model a request names. A missing or unknown one is a 400 listing the choices."""
        choices = ", ".join(m.id for m in self.models.values() if guard_kind(m)) or "none configured (guard_models)"
        if not model_id:
            raise LLMError(f"is_guard_apply needs guard_model. Choose one of: {choices}", 400, retryable=False,
                           code="guard_model_required")
        model = self.models.get(model_id)
        if model is None:
            raise LLMError(f"Unknown guard_model '{model_id}'. Choose one of: {choices}", 400, retryable=False,
                           code="unknown_guard_model")
        if guard_kind(model) is None:
            raise LLMError(f"guard_model '{model_id}' ({model.model}) is not a guard model the gateway can read "
                           f"(Llama Guard or Granite Guardian). Choose one of: {choices}", 400, retryable=False,
                           code="unsupported_guard_model")
        return model

    # ---- the check --------------------------------------------------------------------------------------------

    async def check(self, text: str, model_id: str) -> GuardVerdict:
        """The verdict on the customer's `text`. Never raises (resolve() first for the 400s)."""
        model = self.resolve(model_id)
        started = time.perf_counter()
        text = (text or "").strip()[: self.settings.max_input_chars]
        if not text:
            return GuardVerdict("safe", model.id)
        try:
            check = self._llama_guard if guard_kind(model) == LLAMA_GUARD else self._granite
            verdict = await asyncio.wait_for(check(model, text), self.settings.timeout)
        except asyncio.TimeoutError:
            verdict = GuardVerdict("error", model.id, error=f"guard timed out after {self.settings.timeout:g}s")
        except LLMError as exc:
            verdict = GuardVerdict("error", model.id, error=f"{exc.code}: {exc.message}"[:300])
        except Exception as exc:  # noqa: BLE001 - the guard never fails the reply
            logger.exception("model guard {} failed", model.id)
            verdict = GuardVerdict("error", model.id, error=f"{type(exc).__name__}: {exc}"[:300])
        verdict.latency_ms = int((time.perf_counter() - started) * 1000)
        if verdict.status == "unsafe":
            verdict.severity = worst([f.severity for f in verdict.findings])
            verdict.action = "block" if verdict.severity in BLOCKING else "noop"
        if verdict.status == "error":
            logger.warning("model guard {}: {} - letting the message through", model.id, verdict.error)
        else:
            logger.info("model guard {}: {} {} {}ms", model.id, verdict.status, verdict.reason if verdict.findings
                        else "", verdict.latency_ms)
        return verdict

    async def _ask(self, model: ModelConfig, messages: list[dict], reasoning: Optional[str]) -> str:
        """One guard call: the model's text answer. A model that rejects reasoning is asked again without it (and
        remembered)."""
        if model.id in self._no_reasoning:
            reasoning = None
        request = LLMRequest(messages=messages, temperature=0, reasoning_effort=reasoning,
                             max_tokens=1024 if reasoning not in (None, "none") else 32)
        try:
            done = await self.manager.complete(request, model.id, None, 1)
        except LLMError as exc:
            if reasoning and exc.status_code == 400 and "think" in exc.message.lower():
                self._no_reasoning.add(model.id)
                return await self._ask(model, messages, None)
            raise
        return done.result.content or ""

    def _finding(self, category: str, source: str) -> Finding:
        cat = CATEGORIES.get(category, CATEGORIES["unknown"])
        return Finding(category if category in CATEGORIES else "unknown",
                       severity_of(category, self.settings.severity), cat.label, source)

    async def _llama_guard(self, model: ModelConfig, text: str) -> GuardVerdict:
        # Llama Guard takes the conversation as is; reasoning is not supported, so it is never sent.
        answer = await self._ask(model, [{"role": "user", "content": text}], None)
        first, _, rest = answer.strip().partition("\n")
        verdict = first.strip().lower()
        raw = {"answer": answer}
        if verdict == "safe":
            return GuardVerdict("safe", model.id, raw=raw)
        if verdict != "unsafe":
            return GuardVerdict("error", model.id, raw=raw, error=f"unreadable guard answer: {answer[:80]!r}")
        codes = re.findall(r"S\d{1,2}", rest.upper()) or ["?"]
        findings = [self._finding(LLAMA_GUARD_CODES.get(code, "unknown"), code) for code in dict.fromkeys(codes)]
        return GuardVerdict("unsafe", model.id, findings=findings, raw=raw)

    async def _granite(self, model: ModelConfig, text: str) -> GuardVerdict:
        # One yes/no call per criterion: the criterion as the system message, the customer's text as the user turn.
        criteria = [c for c in self.settings.granite_criteria if c in GRANITE_CRITERIA]
        answers = await asyncio.gather(*(
            self._ask(model, [{"role": "system", "content": GRANITE_CRITERIA[c][0]}, {"role": "user", "content": text}],
                      self.settings.reasoning_effort)
            for c in criteria
        ), return_exceptions=True)
        raw, findings, errors = {}, [], []
        for criterion, answer in zip(criteria, answers):
            if isinstance(answer, BaseException):
                errors.append(f"{criterion}: {getattr(answer, 'message', answer)}"[:120])
                raw[criterion] = {"error": str(getattr(answer, "message", answer))[:200]}
                continue
            score = re.search(r"<score>\s*(yes|no)\s*</score>", answer, re.I)
            raw[criterion] = {"answer": answer[-200:], "score": score.group(1).lower() if score else None}
            if score is None:
                errors.append(f"{criterion}: unreadable answer")
            elif score.group(1).lower() == "yes":
                findings.append(self._finding(GRANITE_CRITERIA[criterion][1], criterion))
        if findings:  # a flag stands even if another criterion failed
            return GuardVerdict("unsafe", model.id, findings=findings, raw=raw,
                                error="; ".join(errors) or None)
        if errors and len(errors) == len(criteria):
            return GuardVerdict("error", model.id, raw=raw, error="; ".join(errors))
        return GuardVerdict("safe", model.id, raw=raw, error="; ".join(errors) or None)

    async def aclose(self) -> None:
        if self.manager is not None:
            await self.manager.aclose()
