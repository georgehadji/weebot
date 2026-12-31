"""ToolExecutor — isolated tool dispatch for ExecutorAgent.

Responsible for executing individual tool calls and batches, managing
pre/post hooks, timeouts, and end-of-step summarization.  Extracted
from the original ExecutorAgent god class.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from typing import Any
from collections.abc import AsyncGenerator
from collections import deque

from weebot.application.models.tool_collection import ToolCollection
from weebot.application.agents.executor._session_scope import SessionScope, get_session_scope
from weebot.application.agents.executor._system_prompt import load_executor_system_prompt
from weebot.application.agents.executor._turn_checkpoint import checkpoint_before_change
from weebot.application.middleware.base import Deny
from weebot.application.services.tool_arg_coercion import Coercion, coerce_args
from weebot.application.services.verification_evidence import (
    CODE_WRITTEN,
    VERIFICATION_RAN,
    classify_verification_command,
    hides_exit_code,
    is_source_file,
)
from weebot.application.services.tool_call_repair import repair_json_string
from weebot.config.constants import TEMPERATURE_BALANCED
from weebot.core.egress_guard import HostClass, classify_host, is_enforcing, rememberable
from weebot.core.background_tasks import get_background_tasks
from weebot.core.effect_key import effect_key, step_scope
from weebot.core.log_context import bind_step
from weebot.core.trust_boundary import must_taint, taints_after_network, trust_of
from weebot.domain.models.output_trust import OutputTrust
from weebot.domain.models.event import AgentEvent, MessageEvent
from weebot.domain.models.tool_result import ToolResult

logger = logging.getLogger(__name__)


def _egress_blocked_result(name: str, decision) -> ToolResult:
    """Build the ToolResult returned in place of a blocked outbound call."""
    reasons_txt = ", ".join(r.value for r in decision.reasons)
    recipient_txt = f" to '{decision.recipient}'" if decision.recipient else ""
    message = (
        f"Outbound action blocked — requires human approval. "
        f"Tool '{name}'{recipient_txt} was stopped because: {reasons_txt}. "
        f"Detected patterns: {decision.detected_patterns[:3] or 'none'}. "
        f"To proceed, a human must explicitly approve this send."
    )
    return ToolResult.error_result(error=message, output=message, tool_name=name)


async def _ask_about_egress(session_id: str, name: str, args: dict, decision) -> ToolResult | None:
    """Route an egress ASK to the approval channel (ADR-013, W3.5).

    None means "approved, run it". The default Deny channel returns the same
    blocked result as before; Flow pause returns a pending result that
    ExecutorAgent turns into a ToolApprovalEvent; Console asks on the terminal.
    A new host with nothing else wrong may be allowlisted for good ("always").
    """
    from weebot.application.ports.approval_port import ApprovalOutcome, ToolCallApproval
    from weebot.application.services import tool_approval
    from weebot.core.approval import call_fingerprint
    from weebot.core.egress_guard import EgressReason

    first_time_only = decision.reasons == [EgressReason.FIRST_TIME_RECIPIENT]
    request = ToolCallApproval(
        session_id=session_id,
        tool_name=name,
        arguments=dict(args),
        fingerprint=call_fingerprint(name, args),
        guard="egress_guard",
        reason=decision.summary,
        allow_always=rememberable(decision.recipient) if first_time_only else None,
    )
    outcome = await tool_approval.current_approval().resolve(request)
    if outcome is ApprovalOutcome.APPROVED:
        logger.info("egress_guard: approved by a human — %s", decision.summary)
        return None
    if outcome is ApprovalOutcome.PENDING:
        return tool_approval.pending_result(request)
    logger.warning("egress_guard: blocked outbound tool call — %s", decision.summary)
    return _egress_blocked_result(name, decision)


async def _ask_after_untrusted_content(session_id: str, name: str, args: dict) -> ToolResult | None:
    """Decision D5: in a session that has read untrusted content, a call that does more than
    read goes to the approval channel. None means "approved, run it"."""
    from weebot.application.ports.approval_port import ApprovalOutcome, ToolCallApproval
    from weebot.application.services import tool_approval
    from weebot.core.approval import call_fingerprint

    request = ToolCallApproval(
        session_id=session_id,
        tool_name=name,
        arguments=dict(args),
        fingerprint=call_fingerprint(name, args),
        guard="untrusted_content",
        reason="this session has read untrusted content, and this call does more than read",
    )
    outcome = await tool_approval.current_approval().resolve(request)
    if outcome is ApprovalOutcome.APPROVED:
        return None
    if outcome is ApprovalOutcome.PENDING:
        return tool_approval.pending_result(request)
    logger.warning("untrusted_content: blocked %s", name)
    return tool_approval.denied_result(request)


async def _clear_network_use(
    guard, session_id: str, name: str, args: dict
) -> tuple[ToolResult | None, bool]:
    """Network-off sandbox (W3.9, decision 7): may this download use the network?

    Returns ``(refusal_or_None, network_ok)``. Applies only while
    ``SANDBOX_ALLOW_NETWORK`` is false and the call reaches the network
    (``EgressGuard.network_use``). A known host is cleared; detect-only egress
    mode clears everything; otherwise the first host asks through the ADR-013
    channel, and "always" allowlists it.
    """
    from weebot.config.settings import get_settings

    if get_settings().sandbox_allow_network:
        return None, False  # the sandbox network is on for every call anyway
    uses_network, host = guard.network_use(name, args)
    if not uses_network:
        return None, False
    # A name can point inside the network, so resolve it (off the event loop) before trusting
    # an earlier "always": an internal target asks every time and cannot be stored (A22).
    internal = bool(host) and (
        await asyncio.to_thread(classify_host, host, True) is not HostClass.PUBLIC
    )
    if (not internal and guard.is_known_recipient(host)) or not is_enforcing():
        return None, True

    from weebot.application.ports.approval_port import ApprovalOutcome, ToolCallApproval
    from weebot.application.services import tool_approval
    from weebot.core.approval import call_fingerprint

    request = ToolCallApproval(
        session_id=session_id,
        tool_name=name,
        arguments=dict(args),
        fingerprint=call_fingerprint(name, args),
        guard="sandbox_network",
        reason=f"network access to {host or 'an unknown host'} (the sandbox network is off)",
        allow_always=None if internal else rememberable(host),
    )
    outcome = await tool_approval.current_approval().resolve(request)
    if outcome is ApprovalOutcome.APPROVED:
        return None, True
    if outcome is ApprovalOutcome.PENDING:
        return tool_approval.pending_result(request), False
    message = (
        f"Network access to {host or 'an unknown host'} needs approval: the sandbox network "
        "is off (SANDBOX_ALLOW_NETWORK=false). Approve it from the CLI or web UI, or allowlist "
        "the host."
    )
    return ToolResult.error_result(error=message, output=message, tool_name=name), False


def _is_local_url(url: str) -> bool:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return parsed.scheme == "file" or parsed.hostname in ("localhost", "127.0.0.1", "::1")


# Per-session security state (taint, tab locality, written files, hydration marker)
# lives in a `SessionScope`, not in module-level containers: see _session_scope.py for
# why it has an owner and a lifecycle (WB-03). The event store is the record; the scope
# is the cache, replayed once per session by _hydrate_session_state.

class ToolExecutor:
    """Executes tool calls with pre/post hooks, timeouts, and batching.

    Receives its dependencies via constructor so ExecutorAgent stays
    focused on step orchestration.
    """

    def __init__(
        self,
        tools: ToolCollection,
        hooks=None,  # HookRegistryPort | None
        conversation_buffer: deque | None = None,
        system_prompt: str | None = None,
        llm=None,  # LLMPort
        model: str | None = None,
        egress_guard=None,  # EgressGuard | None — resolved from DI when omitted
        effect_ledger=None,  # EffectLedger | None — outbound actions already taken (ORCH-2)
        session_scope: SessionScope | None = None,
        workspace_checkpoints=None,  # WorkspaceCheckpointPort | None (H5)
        middleware_chain=None,  # MiddlewareChain | None: before_tool_call, transform_tool_result
    ) -> None:
        self._middleware_chain = middleware_chain
        self._workspace_checkpoints = workspace_checkpoints
        self._effect_ledger = effect_ledger
        self._current_step_scope: str = ""
        self._step_description: str = ""
        self._tools = tools
        self._hooks = hooks
        # `is None`, not `or`: the shared buffer is still empty here, and an empty one is falsy.
        self._conversation_buffer = (
            deque(maxlen=15) if conversation_buffer is None else conversation_buffer
        )
        self._system_prompt = system_prompt
        self._llm = llm
        self._model = model
        self._current_step_id: str = ""
        self._current_turn_id: str = ""
        self._current_session_id: str = ""
        self._egress_guard = egress_guard
        self._egress_guard_resolved: bool = egress_guard is not None
        # Per-session state outlives this executor: one is built per step (WB-03).
        self._scope = session_scope if session_scope is not None else get_session_scope()
        # True once any untrusted-output tool has run in this session. Egress
        # after that point always needs approval — the injected content is the
        # payload (the "lethal trifecta" escalation in egress_guard.py).
        self._tainted_here: bool = False
        # Flag writes started by the sync taint setter, awaited before a result is returned.
        self._pending_flags: list[asyncio.Task] = []

    @property
    def _untrusted_context_active(self) -> bool:
        # Per session, not per executor: each step builds a fresh executor.
        return self._tainted_here or self._scope.is_tainted(self._current_session_id)

    @_untrusted_context_active.setter
    def _untrusted_context_active(self, value: bool) -> None:
        self._tainted_here = value
        if value and self._scope.mark_tainted(self._current_session_id):
            self._persist_flag("tainted")

    # ── Dynamic context ────────────────────────────────────────────

    def set_step_context(self, step_id: str, session_id: str, step_description: str = "") -> None:
        """Update the current step/session context (called at step start)."""
        self._current_step_id = step_id
        # Step ids are positional, so every plan of a session has a "step-1".
        self._current_turn_id = f"{step_id}@{uuid.uuid4().hex[:8]}"
        self._current_session_id = session_id
        self._step_description = step_description
        self._current_step_scope = step_scope(step_description)
        # Every log record from this step's tools, cascade and adapters carries the ids.
        bind_step(step_id, session_id)

    def _persist_flag(self, kind: str, **data: Any) -> None:
        """Append a security-state change to the event store without blocking the caller."""
        if self._effect_ledger is None or not self._current_session_id:
            return
        try:
            self._pending_flags.append(
                get_background_tasks().spawn(
                    self._effect_ledger.note_flag(self._current_session_id, kind, **data),
                    name=f"session-flag-{kind}",
                )
            )
        except RuntimeError:
            logger.debug("no running loop; %s flag not persisted", kind)

    async def _flush_flags(self) -> None:
        """Wait for this executor's flag writes, so a result is never returned ahead of them.

        The setter that taints a session is sync, so it can only start the write. A crash
        after the caller sees the result can therefore no longer lose the taint row.
        """
        pending, self._pending_flags = self._pending_flags, []
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _hydrate_session_state(self) -> None:
        """Replay this session's persisted taint, local-tab and written-file state once."""
        sid = self._current_session_id
        if self._effect_ledger is None or not sid:
            return
        if not await self._scope.hydrate(sid, self._replay_flags):
            # The store could not be read, so the taint is unknown: assume it for this
            # executor's step (fail closed) and read the store again on the next one.
            self._tainted_here = True

    async def _replay_flags(self) -> bool:
        """Apply the session's flag rows to the scope; False when the store is unreadable."""
        sid = self._current_session_id
        rows = await self._effect_ledger.flags(sid)  # type: ignore[union-attr]
        if rows is None:
            return False
        for row in rows:
            kind = row.get("kind")
            if kind == "tainted":
                self._scope.mark_tainted(sid)
            elif kind == "local_tab":
                self._scope.set_local_tab(sid, bool(row.get("local")))
            elif kind == "file_written" and row.get("path"):
                self._scope.note_written_file(sid, str(row["path"]))
        return True

    def _effect_id(self, name: str, args: dict[str, Any]) -> str:
        """The ledger key of this call: session, step, tool and canonical arguments."""
        canonical = self._tools.canonical_args(name, args) if hasattr(
            self._tools, "canonical_args"
        ) else dict(args)
        return effect_key(
            self._current_session_id,
            self._current_step_id,
            self._current_step_scope,
            name,
            canonical,
        )

    def _get_step_id(self) -> str:
        return self._current_step_id or "unknown"

    # ── Egress guard ───────────────────────────────────────────────

    def _get_egress_guard(self):
        """Construct this executor's EgressGuard, lazily.

        Only a SUCCESSFUL resolution latches. The previous version set
        `_egress_guard_resolved = True` before the `try`, so if both the DI
        lookup and the direct construction failed, `_egress_guard` stayed None
        and the early return above handed None back for the rest of the
        session — with `if guard is not None:` at the call site skipping
        classification entirely. The log said so in plain words: "outbound tool
        calls will NOT be gated". One construction hiccup ungated every
        subsequent send.

        Retrying is cheap next to that, and a transient failure now self-heals.
        """
        if self._egress_guard_resolved:
            return self._egress_guard
        from weebot.core.egress_guard import EgressGuard

        # Constructed directly. This used to build and configure a whole
        # Container() first, but its EgressGuard factory is `EgressGuard()` and
        # a fresh container shares nothing, so the result was the same (W5.3).
        try:
            self._egress_guard = EgressGuard()
        except Exception:
            logger.error(
                "egress_guard: unavailable — outbound tool calls will be BLOCKED "
                "while enforcement is on",
                exc_info=True,
            )
            self._egress_guard = None
            return None
        self._egress_guard_resolved = True
        return self._egress_guard

    @staticmethod
    def _could_be_egress(tool_name: str) -> bool:
        """Conservative name check for when the guard itself is unavailable.

        A security gate that cannot run must not report clean. Without the
        guard there is no way to inspect a bash command or a browser action, so
        the whole family is treated as outbound. Deliberately broader than
        `EgressGuard._detect_egress`: this runs only when the real classifier
        could not be built, and being wrong in the permissive direction is the
        failure this replaces.
        """
        from weebot.core.egress_guard import (
            _BROWSER_EGRESS_TOOLS,
            _NOTIFICATION_TOOLS,
        )

        lowered = tool_name.lower()
        if lowered in _BROWSER_EGRESS_TOOLS or lowered in _NOTIFICATION_TOOLS:
            return True
        return lowered in {"atomic_mail", "bash", "bash_tool", "powershell", "shell"}

    # ── Batch execution ────────────────────────────────────────────

    async def execute_tool_batch(self, tool_calls: list[dict]) -> list[ToolResult]:
        """Execute tool calls concurrently; return results in declared order.

        Per-tool concurrency capping (``max_concurrent``) is enforced by
        ``ToolCollection.execute()`` via its per-tool semaphore registry.
        One failure does not cancel the batch — error results are placed
        in the correct slot.
        """
        if not tool_calls:
            return []
        tasks: list[asyncio.Task[ToolResult]] = []
        for tc in tool_calls:
            tasks.append(asyncio.ensure_future(self._execute_single_tool_call(tc)))
        return await asyncio.gather(*tasks)

    # ── Single tool execution ──────────────────────────────────────

    async def execute_tool(
        self, name: str, arguments: str | dict[str, Any] | None = None
    ) -> ToolResult:
        """Execute a single tool call by name and arguments.

        Handles JSON argument parsing, pre/post hooks, and timeout.
        """
        if isinstance(arguments, str):
            try:
                args = json.loads(arguments)
                if not isinstance(args, dict):
                    return ToolResult.error_result(
                        error=f"Invalid tool arguments JSON for '{name}': expected object.",
                        output=f"Invalid tool arguments JSON for '{name}'.",
                        tool_name=name,
                    )
            except json.JSONDecodeError:
                # Attempt repair before giving up
                repaired = repair_json_string(arguments)
                if repaired is not None:
                    try:
                        args = json.loads(repaired)
                        if not isinstance(args, dict):
                            return ToolResult.error_result(
                                error=f"Invalid tool arguments JSON for '{name}': expected object.",
                                output=f"Invalid tool arguments JSON for '{name}'.",
                                tool_name=name,
                            )
                    except json.JSONDecodeError:
                        return ToolResult.error_result(
                            error=f"Invalid tool arguments JSON for '{name}': unrepairable.",
                            output=f"Invalid tool arguments JSON for '{name}'.",
                            tool_name=name,
                        )
                else:
                    return ToolResult.error_result(
                        error=f"Invalid tool arguments JSON for '{name}': unrepairable.",
                        output=f"Invalid tool arguments JSON for '{name}'.",
                        tool_name=name,
                    )
        else:
            args = arguments or {}

        # One canonical name for every check and for dispatch (R24): a fuzzy match used to
        # run under a name the egress check had never seen.
        resolve = getattr(self._tools, "resolve_name", None)
        if resolve is not None:
            name = resolve(name) or name

        await self._hydrate_session_state()

        # Determine effective timeout
        tool_obj = self._tools.get_tool(name)
        # H16: fit the arguments to the tool's own schema ("3" -> 3), then let middleware
        # rewrite or deny the call. Every check below sees the coerced arguments.
        schema = getattr(tool_obj, "parameters", None)
        coerced: tuple[Coercion, ...] = ()
        if isinstance(schema, dict):
            args, coerced = coerce_args(schema, args)
            if coerced:
                logger.info("coerced %d argument(s) for %s", len(coerced), name)
        chain = self._middleware_chain
        tool_call = None
        if chain is not None and not chain.is_empty():
            outcome = await chain.apply_before_tool_call(name, args)
            if isinstance(outcome, Deny):
                msg = f"Tool call '{name}' was denied: {outcome.reason}"
                return ToolResult.error_result(error=msg, output=msg, tool_name=name)
            tool_call, args = outcome, outcome.arguments
        timeout = float(getattr(tool_obj, "default_timeout_seconds", 60) if tool_obj else 60)
        if "timeout" in args:
            with contextlib.suppress(ValueError, TypeError):
                timeout = min(float(args["timeout"]) + 5.0, 305.0)
        if name == "python_execute":
            # H17: tool calls the code makes are the tools' time, not the code's. The kernel
            # holds the code to its own timeout; this is only the ceiling on the whole run.
            timeout = 305.0

        # Pre-tool hook
        if self._hooks is not None:
            await self._hooks.execute_hooks(
                "pre_tool_call",
                {
                    "session_id": self._current_session_id,
                    "step_id": self._get_step_id(),
                    "tool_name": name,
                    "tool_args": args,
                },
            )

        # Gate outbound sends before they execute: payloads carrying secrets,
        # first-time recipients, and any egress from a session that has already
        # ingested untrusted content.
        guard = self._get_egress_guard()
        if guard is None:
            # The gate could not be built. Under the fail-closed policy for
            # security gates, an outbound-capable tool is refused rather than
            # waved through; everything else proceeds, so an unrelated import
            # error does not brick the agent.
            if is_enforcing() and self._could_be_egress(name):
                logger.error(
                    "egress_guard: unavailable — refusing possibly-outbound tool %r", name
                )
                _msg = (
                    f"Egress guard unavailable — '{name}' refused. A security gate "
                    f"that cannot verify does not report clean."
                )
                return ToolResult.error_result(error=_msg, output=_msg, tool_name=name)
        approved_call = ""
        effect_to_record = ""  # set when this call is an egress the ledger should remember
        network_ok = False  # W3.9: does this call get sandbox network?
        cleared_hosts: frozenset[str] | None = None  # H23: the hosts it may reach; None = any
        if guard is not None:
            from weebot.config.settings import get_settings
            from weebot.core.approval_policy import is_output_only_python

            local_python_safe = (
                get_settings().auto_approve_local_after_untrusted
                and name in {"python_execute", "python"}
                and is_output_only_python(str(args.get("code", "")))
            )
            decision = guard.classify(
                name,
                args,
                untrusted_context_active=self._untrusted_context_active,
                local_python_safe=local_python_safe,
            )
            # ORCH-2: an outbound action this session already completed is not
            # repeated, and a replay never reaches the approval gate below (the
            # action is not happening again, so there is nothing to approve).
            if (
                self._effect_ledger is not None
                and decision.is_egress
                and not decision.network_only
                and self._current_session_id
            ):
                effect_id = self._effect_id(name, args)
                prior = await self._effect_ledger.lookup(self._current_session_id, effect_id)
                if prior is not None:
                    await self._effect_ledger.note_replay(self._current_session_id, effect_id, name)
                    summary = prior.get("summary", "")
                    note = (
                        f"'{name}' already ran earlier in this session with these arguments"
                        f"{': ' + summary if summary else ''}. Not repeated."
                    )
                    return ToolResult.success_result(
                        output=note, replayed=True, effect_key=effect_id, tool_name=name
                    )
                effect_to_record = effect_id
            if decision.requires_approval:
                if is_enforcing():
                    refused = await _ask_about_egress(
                        self._current_session_id, name, args, decision
                    )
                    if refused is not None:
                        return refused
                    from weebot.core.approval import call_fingerprint

                    approved_call = call_fingerprint(name, args)
                else:
                    logger.warning(
                        "egress_guard: detect-only mode, allowing — %s", decision.summary
                    )
            # Egress that passed (allowlisted, approved, or detect-only) may use
            # the network; other network use (downloads) is cleared below.
            network_ok = decision.is_egress
            if not network_ok:
                refused, network_ok = await _clear_network_use(
                    guard, self._current_session_id, name, args
                )
                if refused is not None:
                    return refused
            if network_ok:
                cleared_hosts = guard.network_hosts(name, args)
                if cleared_hosts is None and decision.recipient:
                    cleared_hosts = frozenset({decision.recipient.lower()})

        # Decision D5: after untrusted content, a call that does more than read asks, even
        # when nothing leaves the machine. An egress approval above already covers the call.
        if not approved_call and self._untrusted_context_active:
            from weebot.application.services.tool_guards import reads_only, shell_guard_mode

            if not (local_python_safe or reads_only(name, args)):
                if shell_guard_mode() != "enforce":
                    logger.warning("untrusted_content would ask: %s", name)
                else:
                    refused = await _ask_after_untrusted_content(
                        self._current_session_id, name, args
                    )
                    if refused is not None:
                        return refused
                    from weebot.core.approval import call_fingerprint

                    approved_call = call_fingerprint(name, args)

        await checkpoint_before_change(self, name, args)

        import time as _timer

        from weebot.application.ports.sandbox_port import network_cleared_for_call
        from weebot.application.services.tool_approval import approval_scope
        from weebot.application.services.tool_rpc import tool_rpc_scope

        _t0 = _timer.monotonic()
        try:
            # The session and any approval just given travel with the call, so
            # GuardedTool resolves its own ASK against the same session and does
            # not ask again for a call a human approved here (ADR-013).
            with (
                approval_scope(
                    session_id=self._current_session_id,
                    approved_call=approved_call,
                    tainted=self._untrusted_context_active,
                    step_description=self._step_description,
                ),
                network_cleared_for_call(cleared_hosts) if network_ok else contextlib.nullcontext(),
                # H17: code in a persistent kernel reaches tools back through this executor.
                tool_rpc_scope(self.execute_tool)
                if name == "python_execute"
                else contextlib.nullcontext(),
            ):
                result = await asyncio.wait_for(
                    self._tools.execute(_name=name, **args), timeout=timeout
                )
        except TimeoutError:
            logger.warning("Tool %s timed out after %.0fs", name, timeout)
            return ToolResult.error_result(
                error=f"Tool '{name}' timed out after {int(timeout)}s.",
                output=f"Tool '{name}' timed out after {int(timeout)}s.",
                timeout_seconds=timeout,
                tool_name=name,
            )
        _elapsed = (_timer.monotonic() - _t0) * 1000

        # Remember a completed outbound action. A failed or paused call is not
        # recorded: a retry of a send that never happened must go ahead.
        if (
            effect_to_record
            and self._effect_ledger is not None
            and not getattr(result, "is_error", False)
            and not (getattr(result, "data", None) or {}).get("approval_required")
        ):
            await self._effect_ledger.record(
                self._current_session_id, effect_to_record, name, str(result)[:500], ok=True
            )

        # Post-tool hook
        if self._hooks is not None:
            await self._hooks.execute_hooks(
                "post_tool_call",
                {
                    "session_id": self._current_session_id,
                    "step_id": self._get_step_id(),
                    "tool_name": name,
                    "tool_args": args,
                    "result": result,
                    "elapsed_ms": _elapsed,
                    "success": not isinstance(result, Exception),
                },
            )

        # External content has now entered the session; taint it so later egress
        # needs approval even to an already-known recipient. Errors carry no
        # external content, so they do not taint (D1; pinned in must_taint).
        #
        # Narrower than the fence in _base.py: fencing is free, this taint is
        # sticky for the rest of the session. The tool's declared OutputTrust
        # decides, and an unregistered name is EXTERNAL.
        # A file:// or loopback tab holds no external content, so reading it
        # does not taint. shortcut: tracked per session from the last navigate,
        # not the shared browser's real tab; read the tab URL if that drifts.
        if name == "advanced_browser" and args.get("url"):
            now_local = _is_local_url(str(args["url"]))
            if self._scope.set_local_tab(self._current_session_id, now_local):
                self._persist_flag("local_tab", local=now_local)
        local_page = (
            name == "advanced_browser"
            and self._scope.local_tab(self._current_session_id) is True
        )
        # Writing a file returns only a confirmation; `view` returns its content,
        # which is new only if this session did not write the file.
        own_file = False
        if name == "file_editor":
            path = str(args.get("path", ""))
            own_file = args.get("command") != "view" or self._scope.wrote_file(
                self._current_session_id, path
            )
            if args.get("command") != "view" and not getattr(result, "is_error", False):
                if self._scope.note_written_file(self._current_session_id, path):
                    self._persist_flag("file_written", path=path)
                if is_source_file(path):
                    self._persist_flag(CODE_WRITTEN, path=path)
        elif name in ("bash", "powershell"):
            verification = classify_verification_command(str(args.get("command", "")))
            failed = getattr(result, "is_error", False)
            # A success that came from `| tail` or `|| true` says nothing about the check.
            if verification and (failed or not hides_exit_code(str(args.get("command", "")))):
                self._persist_flag(
                    VERIFICATION_RAN,
                    verification=verification,
                    command=str(args.get("command", ""))[:200],
                    ok=not failed,
                )
        if must_taint(trust_of(tool_obj), getattr(result, "is_error", False)) and not (
            local_page or own_file
        ):
            self._untrusted_context_active = True
        elif guard is not None and taints_after_network(
            trust_of(tool_obj),
            getattr(result, "is_error", False),
            guard.uses_network(name, args),
        ):
            # A LOCAL shell or python call that fetched from the network (git clone, pip
            # install) put third-party text where the model reads it next (F20).
            self._untrusted_context_active = True
        await self._flush_flags()
        if coerced:
            result.metadata["coerced"] = [
                {"path": c.path, "rule": c.rule, "before": c.before, "after": c.after}
                for c in coerced
            ]
        if tool_call is not None:
            result = await chain.apply_transform_tool_result(tool_call, result)
        result.metadata.pop("full_output", None)  # never leaves the executor (H7)
        return result

    def taint_session(self, tool_name: str, is_error: bool) -> None:
        """Taint the session because the injection scan escalated *tool_name* to EXTERNAL.

        Called by the executor when a fixed-schema source returned text the scanner
        flagged; ``must_taint`` still decides, so an error result does not taint.
        """
        if must_taint(OutputTrust.EXTERNAL, is_error):
            logger.warning("session tainted: %s output carried suspected injection", tool_name)
            self._untrusted_context_active = True

    async def _execute_single_tool_call(self, tc: dict[str, Any]) -> ToolResult:
        """Thin wrapper: parse tool call dict and delegate to execute_tool."""
        return await self.execute_tool(
            tc["function"]["name"], tc["function"].get("arguments", "{}")
        )

    # ── Summarization ──────────────────────────────────────────────

    async def summarize(self) -> AsyncGenerator[AgentEvent, None]:
        """Produce an end-of-step LLM summary from the conversation buffer."""
        has_error = any(
            (msg.get("role") == "assistant" and "error" in str(msg.get("content", "")).lower())
            for msg in self._conversation_buffer
        )
        summary_prompt = (
            "Provide a concise summary of what was accomplished, what failed, "
            "and concrete next steps for the user."
            if has_error
            else "Provide a concise summary of what was accomplished."
        )
        self._conversation_buffer.append({"role": "user", "content": summary_prompt})
        system_prompt = self._system_prompt or load_executor_system_prompt()
        messages = [{"role": "system", "content": system_prompt}] + list(self._conversation_buffer)
        response = await self._llm.chat(
            messages=messages, model=self._model, temperature=TEMPERATURE_BALANCED
        )
        yield MessageEvent(role="assistant", message=response.content or "Done.")
