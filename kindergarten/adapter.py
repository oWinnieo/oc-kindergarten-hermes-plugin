"""Hermes hook callbacks to strict, privacy-preserving Bridge v1 events."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from . import PLUGIN_VERSION
from .config import ProfileStore, RuntimeIdentity
from .migration import migrate_profile
from .outbox import SerialOutbox
from .sanitize import sanitize_display_text


logger = logging.getLogger("kirara")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _safe_tool_name(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return "unknown-tool"
    return value.strip()[:128]


def _controlled_tool_outcome(
    result: Any,
    status: Any = None,
    error_type: Any = None,
) -> tuple[bool, bool, bool]:
    normalized_status = status.strip().lower() if isinstance(status, str) else ""
    normalized_error = (
        error_type.strip().lower() if isinstance(error_type, str) else ""
    )
    interrupted = normalized_status in {"cancelled", "canceled", "interrupted"} or (
        normalized_error in {"keyboard_interrupt", "cancelled", "canceled"}
    )
    if interrupted:
        return False, False, True
    if normalized_status in {"error", "failed", "failure"} or normalized_error:
        return False, True, False
    if not isinstance(result, str) or len(result) > 200_000:
        return True, True, False
    try:
        parsed = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        return True, True, False
    if not isinstance(parsed, dict):
        return True, True, False
    if parsed.get("success") is False or parsed.get("ok") is False:
        return False, True, False
    for key in ("exit_code", "exitCode", "returncode", "return_code"):
        code = parsed.get(key)
        if isinstance(code, int) and not isinstance(code, bool) and code != 0:
            return False, True, False
    error = parsed.get("error")
    if error not in (None, "", False, [], {}):
        return False, True, False
    parsed_status = parsed.get("status")
    if isinstance(parsed_status, str) and parsed_status.lower() in {
        "error",
        "failed",
        "failure",
    }:
        return False, True, False
    return True, True, False


class KindergartenHookAdapter:
    def __init__(self, store: ProfileStore | None = None, outbox: SerialOutbox | None = None):
        self.store = store or ProfileStore()
        self.outbox = outbox or SerialOutbox(self.store)

    def start(self) -> None:
        try:
            migration = migrate_profile(self.store)
        except Exception as error:  # never block Hermes start-up
            logger.warning(
                "Kirara could not check the 0.1.x pairing (%s); run 'hermes kirara migrate'.",
                type(error).__name__,
            )
        else:
            if migration["status"] == "migrated":
                logger.warning(
                    "Kirara carried over the 0.1.x pairing of Agent %s; no new pairing needed.",
                    migration["nativeAgentId"],
                )
            if migration["legacyPlugin"] == "enabled":
                logger.warning(
                    "The old oc-kindergarten plugin is still enabled. Disable it: "
                    "hermes plugins disable oc-kindergarten (do not unpair it first)."
                )
        self.store.load_or_create_identity()
        if self.store.load_connection() is not None:
            self.outbox.start()

    def _enqueue(self, hook: str, data: dict[str, Any] | None = None) -> None:
        if self.store.load_connection() is None:
            return
        identity = self.store.load_identity()
        if identity is None:
            return
        # The Gateway may have started before this profile was paired; start the
        # delivery thread on first use so pairing does not need a Gateway restart.
        self.outbox.start()
        self.outbox.enqueue(self._event(identity, hook, data or {}))

    @staticmethod
    def _event(
        identity: RuntimeIdentity,
        hook: str,
        data: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "bridgeVersion": 1,
            "kind": "hermes.hook",
            "bridgeEventId": str(uuid.uuid4()),
            "provider": "hermes",
            "runtimeInstanceId": identity.runtime_instance_id,
            "nativeAgentId": identity.native_agent_id,
            "adapterVersion": PLUGIN_VERSION,
            "hook": hook,
            "observedAt": _utc_now(),
            "data": data,
        }

    def on_session_start(self, **kwargs: Any) -> None:
        self._enqueue("on_session_start", {"isFirstTurn": True})

    def pre_llm_call(self, **kwargs: Any) -> None:
        self._enqueue("pre_llm_call")

    def pre_tool_call(self, **kwargs: Any) -> None:
        self._enqueue(
            "pre_tool_call",
            {"toolName": _safe_tool_name(kwargs.get("tool_name"))},
        )

    def post_tool_call(self, **kwargs: Any) -> None:
        success, completed, interrupted = _controlled_tool_outcome(
            kwargs.get("result"),
            kwargs.get("status"),
            kwargs.get("error_type"),
        )
        data: dict[str, Any] = {
            "toolName": _safe_tool_name(kwargs.get("tool_name")),
            "success": success,
            "completed": completed,
            "interrupted": interrupted,
        }
        duration = kwargs.get("duration_ms")
        if isinstance(duration, int) and not isinstance(duration, bool) and duration >= 0:
            data["durationMs"] = min(duration, 2_147_483_647)
        if not success and not interrupted:
            data["failureCode"] = "tool_failed"
        self._enqueue("post_tool_call", data)

    def post_llm_call(self, **kwargs: Any) -> None:
        data: dict[str, Any] = {}
        connection = self.store.load_connection()
        response = kwargs.get("assistant_response")
        if connection and connection.share_replies and isinstance(response, str):
            sanitized = sanitize_display_text(response)
            if sanitized:
                data["messageContent"] = sanitized
        self._enqueue("post_llm_call", data)

    def on_session_end(self, **kwargs: Any) -> None:
        interrupted = bool(kwargs.get("interrupted", False))
        completed_value = kwargs.get("completed")
        if isinstance(completed_value, bool):
            completed = completed_value
        elif isinstance(kwargs.get("failed"), bool):
            completed = not bool(kwargs.get("failed")) and not interrupted
        else:
            completed = not interrupted
        data: dict[str, Any] = {
            "completed": completed,
            "interrupted": interrupted,
        }
        if not completed and not interrupted:
            data["failureCode"] = "turn_failed"
        self._enqueue("on_session_end", data)

    def on_session_finalize(self, **kwargs: Any) -> None:
        # No server state transition: finalization/reset only clears Hermes
        # conversation identity and must never be interpreted as runtime leave.
        return None

    def on_session_reset(self, **kwargs: Any) -> None:
        return None


def safe_hook(callback):
    """Make plugin failures invisible to the Hermes turn and Gateway."""

    def wrapped(**kwargs: Any):
        try:
            callback(**kwargs)
        except Exception:
            return None
        return None

    return wrapped
