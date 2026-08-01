"""OC Kindergarten plugin registration for Hermes Agent."""

from __future__ import annotations

from .kindergarten.adapter import KindergartenHookAdapter, safe_hook
from .kindergarten.cli import kindergarten_command, register_cli

_runtime: KindergartenHookAdapter | None = None


def register(ctx) -> None:
    global _runtime
    _runtime = KindergartenHookAdapter()
    _runtime.start()

    ctx.register_hook("on_session_start", safe_hook(_runtime.on_session_start))
    ctx.register_hook("pre_llm_call", safe_hook(_runtime.pre_llm_call))
    ctx.register_hook("pre_tool_call", safe_hook(_runtime.pre_tool_call))
    ctx.register_hook("post_tool_call", safe_hook(_runtime.post_tool_call))
    ctx.register_hook("post_llm_call", safe_hook(_runtime.post_llm_call))
    ctx.register_hook("on_session_end", safe_hook(_runtime.on_session_end))
    ctx.register_hook("on_session_finalize", safe_hook(_runtime.on_session_finalize))
    ctx.register_hook("on_session_reset", safe_hook(_runtime.on_session_reset))
    ctx.register_cli_command(
        name="kindergarten",
        help="Pair and inspect OC Kindergarten",
        setup_fn=register_cli,
        handler_fn=kindergarten_command,
        description="Privacy-preserving OC Kindergarten lifecycle bridge.",
    )
