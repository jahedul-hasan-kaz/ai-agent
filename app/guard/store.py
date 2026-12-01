"""
What the model guard writes (app/guard/model_guard.py decides; this records).

* leads_block: one row per flagged message, blocked or not (migrations/2026-12-01_leads_block.sql). Always written
  when the database is reachable: it is the guard's own log, not the customer's state.
* The block itself (critical/high): public.process_opt_out(tenant, lead, phone, 'guard:<category>(<severity>)') -
  the same call the opt-out gate makes: a dnc row, the lead's cadences stopped, the lead `opted_out`. Like the gate it
  follows tools.write_mode (dry_run: nothing) and request.record_opt_out (false: nothing).

Neither ever raises: a failed write is logged and reported, and the reply is still <NOOP>.
"""
import json
import time
from dataclasses import dataclass
from typing import Any, Optional

from loguru import logger

_INSERT_SQL = """
INSERT INTO public.leads_block (tenant_id, lead_id, thread_key, email, used_model_name, input_message, output_message,
                                raw_guard_model_json, block_reason, severity, is_blocked)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11)
RETURNING id
"""
_OPT_OUT_SQL = "SELECT public.process_opt_out(p_tenant_id => $1, p_lead_id => $2, p_phone => $3, p_reason => $4)"


@dataclass
class BlockResult:
    attempted: bool
    ok: bool
    written: bool  # false in dry_run / record_opt_out=false
    error: Optional[str] = None
    latency_ms: int = 0


async def block_lead(pool, lead: Optional[dict], reason: str, live: bool, record: bool) -> BlockResult:
    """Opt the lead out for a critical/high finding. No lead (unknown sender): nothing to block."""
    if not lead:
        return BlockResult(False, False, False, "no lead on file for this customer")
    if not record or not live:
        return BlockResult(True, True, False)  # decided, but this request writes nothing
    if pool is None:
        return BlockResult(True, False, False, "the dealership database is not reachable")
    started = time.perf_counter()
    error = None
    try:
        raw = await pool.fetchval(_OPT_OUT_SQL, lead["tenant_id"], lead["id"], lead.get("phone"), reason[:500])
        result = json.loads(raw) if isinstance(raw, str) else (raw or {})
        if result.get("success") is not True:
            error = f"process_opt_out: {result}"[:300]
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"[:300]
    if error:
        logger.error("model guard: could not opt out lead {}: {}", lead.get("id"), error)
    return BlockResult(True, error is None, error is None, error, int((time.perf_counter() - started) * 1000))


async def log_block(
    pool, *, tenant_id: Any, lead_id: Any, thread_key: Optional[str], email: Optional[str], model: str,
    input_message: str, output_message: str, raw: dict, reason: str, severity: str, blocked: bool,
) -> Optional[int]:
    """One leads_block row; its id, or None when it could not be written (logged)."""
    if pool is None:
        logger.warning("model guard: leads_block not written: the database is not reachable")
        return None
    try:
        return await pool.fetchval(
            _INSERT_SQL, tenant_id, lead_id, thread_key, email, model, input_message, output_message,
            json.dumps(raw, default=str), reason, severity, blocked,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("model guard: leads_block not written: {}", f"{type(exc).__name__}: {exc}"[:300])
        return None
