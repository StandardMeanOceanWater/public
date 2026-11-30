"""Hermes plugin entry point for fact-gate."""

from __future__ import annotations

import datetime
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
from typing import Any, Optional

try:
    from . import fact_gate
except ImportError:
    import fact_gate

GATE_SHA12 = fact_gate.gate_sha256()[:12]

_CTX: Any = None
_LOG_LOCK_PATH: Optional[Path] = None
_LOGGER = logging.getLogger("hermes_fact_gate.audit")
_LOGGER.propagate = False
_LOGGER.setLevel(logging.INFO)

_PROMPT_HINT = (
    "When writing to fact_store (add/change/correct), keep each record atomic "
    "(single fact, <=75 CJK chars or <=50 English words under standard preset), "
    "include origin/source provenance, avoid relative dates (use YYYY-MM-DD), "
    "and follow the fact-gate skill rules."
)


def _as_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in ("1", "true", "yes", "on"):
            return True
        if norm in ("0", "false", "no", "off", ""):
            return False
    return default


def _get_cfg(key: str, default: Any = None) -> Any:
    if _CTX is None:
        return default
    try:
        return _CTX.get_config(key, default)
    except Exception:
        return default


def _resolve_log_path() -> Path:
    env_path = os.environ.get("FACT_GATE_LOG")
    if env_path:
        return Path(env_path)
    if _CTX is not None:
        try:
            data_dir = getattr(_CTX.state, "data_dir", None)
            if data_dir:
                return Path(data_dir) / "fact-gate.log"
        except Exception:
            pass
    hermes_home = os.environ.get("HERMES_HOME")
    if hermes_home:
        return Path(hermes_home) / "logs" / "fact-gate.log"
    return Path.home() / ".hermes" / "logs" / "fact-gate.log"


def _close_handlers() -> None:
    for handler in list(_LOGGER.handlers):
        _LOGGER.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def _get_logger(log_path: Path) -> logging.Logger:
    global _LOG_LOCK_PATH
    resolved = log_path.resolve()
    if _LOG_LOCK_PATH != resolved or not _LOGGER.handlers:
        _close_handlers()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            resolved,
            maxBytes=1_048_576,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        _LOGGER.addHandler(handler)
        _LOG_LOCK_PATH = resolved
    return _LOGGER


def _write_audit(payload: dict[str, Any]) -> None:
    log_path = _resolve_log_path()
    audit_logger = _get_logger(log_path)
    audit_logger.info(json.dumps(payload, ensure_ascii=False))


def on_pre_tool_call(
    tool_name: str = "",
    args: Any = None,
    session_id: str = "",
    **kwargs: Any,
) -> Optional[dict[str, Any]]:
    """Inspect fact_store calls before execution; block REJECT when enforce=True."""
    del kwargs
    if tool_name != "fact_store":
        return None
    try:
        if isinstance(args, dict) and args.get("action") in fact_gate.READ_ACTIONS:
            return None

        raw_preset = _get_cfg("preset", "standard")
        preset = raw_preset.strip().lower() if isinstance(raw_preset, str) else "standard"
        if preset not in ("standard", "strict"):
            preset = "standard"
        result = fact_gate.check(
            args,
            preset=preset,
            max_cjk=_get_cfg("max_cjk", None),
            max_words=_get_cfg("max_words", None),
            require_origin=_get_cfg("require_origin", None),
            cjk_body_policy=_get_cfg("cjk_body_policy", None),
            body_language=_get_cfg("body_language", None),
            enforce_pointer_format=_get_cfg("enforce_pointer_format", None),
            over_length_hint=_get_cfg("over_length_hint", None),
        )
        enforce = _as_bool(_get_cfg("enforce", True), True)
        verdict = result.get("verdict", "PASS")
        action_hint = result.get("action_hint")
        reason = "; ".join(result.get("messages") or [])
        decision = "block" if (verdict == "REJECT" and enforce) else "allow"

        try:
            _write_audit({
                "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "gate": "fact-gate",
                "action": args.get("action") if isinstance(args, dict) else None,
                "verdict": verdict,
                "codes": result.get("codes", []),
                "action_hint": action_hint,
                "enforce": enforce,
                "decision": decision,
                "gate_sha256": GATE_SHA12,
                "session_id": session_id,
                "reason": reason,
            })
        except Exception:
            pass

        if decision == "block":
            hint = action_hint or "SELF_FIX"
            return {
                "action": "block",
                "message": f"[fact-gate REJECT | {hint}] {reason}",
            }
        return None
    except Exception as exc:
        try:
            _write_audit({
                "ts": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "gate": "error",
                "error_type": type(exc).__name__,
                "gate_sha256": GATE_SHA12,
                "session_id": session_id,
            })
        except Exception:
            pass
        return None


def register(ctx: Any) -> None:
    """Register fact-gate hook, skill, and optional system prompt hint."""
    global _CTX
    _CTX = ctx
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    skill_path = Path(__file__).resolve().parent / "skills" / "fact-gate" / "SKILL.md"
    ctx.register_skill(
        "fact-gate",
        skill_path,
        description="Controlled-language and provenance rules for Hermes fact_store writes.",
    )
    if _as_bool(_get_cfg("inject_prompt_hint", True), True) and hasattr(ctx, "register_system_prompt_section"):
        ctx.register_system_prompt_section("fact-gate", _PROMPT_HINT)
