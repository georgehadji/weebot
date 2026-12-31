"""Direct-or-fallback LLM adapter — primary provider with OpenRouter safety net.

Tries the *primary* (direct provider) adapter first.  If the call fails
or the adapter has no API key configured, it falls back to *secondary*
(OpenRouter).  This pattern ensures Kimi models prefer ``KIMI_API_KEY``
and DeepSeek models prefer ``DEEPSEEK_API_KEY`` while OpenRouter serves
as a universal safety net.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from weebot.application.ports.llm_port import LLMPort, LLMResponse
from weebot.core.circuit_breaker import CircuitBreaker

logger = logging.getLogger(__name__)


class DirectOrFallbackAdapter(LLMPort):
    """Wraps a primary (direct) adapter with an OpenRouter fallback.

    Resolution logic:
    1. If the primary adapter has no API key → use secondary immediately.
    2. Try the primary adapter.  If it succeeds → return.
    3. If the primary fails (any exception) → log, then try secondary.
    4. If secondary also fails → re-raise the secondary exception.

    The *model* parameter is **not** passed through to the primary
    adapter — the primary uses the native provider model name set at
    construction time.  The secondary (OpenRouter) receives whatever
    *model* the caller provided, which is the OpenRouter-prefixed name.

    Args:
        primary: The direct-provider adapter (e.g. MoonshotAdapter,
                 DeepSeekAdapter).
        secondary: The OpenRouter fallback adapter.
        primary_label: Human-readable label for logging (e.g. "kimi-direct").
    """

    # Maximum consecutive fallback failures before we refuse to route
    # further traffic to a dead endpoint. Prevents the silent 401 cascade.
    _MAX_FALLBACK_FAILURES: int = 3

    # Maximum consecutive primary (direct provider) failures before we
    # skip the primary and route directly to OpenRouter.  At 3, a provider
    # that's been down for ~3 cascade cycles (45s+ at 15s timeout) will be
    # bypassed, preventing cascading latency.
    _MAX_PRIMARY_FAILURES: int = 3

    # After this long an open circuit lets one probe through (half-open); a success
    # closes it, a failure reopens it.
    _COOLDOWN_S: float = 60.0

    def __init__(
        self,
        primary: LLMPort,
        secondary: LLMPort,
        primary_label: str = "direct",
        model_prefix: str = "",
    ) -> None:
        self._primary = primary
        self._secondary = secondary
        self._label = primary_label
        self._model_prefix = model_prefix  # e.g. "x-ai/" — stripped when forwarding to primary
        # Seconds the direct call may take before the fallback gets its turn. Must be below
        # the caller's own timeout, which would otherwise cancel both. None: no limit.
        self.primary_timeout: float | None = None
        self._rebuild_breaker()

    def _rebuild_breaker(self) -> None:
        # Entities "primary" (the direct provider) and "fallback" (OpenRouter). No jitter or
        # probe stagger: this adapter is one caller, not a herd.
        self._breaker = CircuitBreaker(
            failure_threshold=self._MAX_PRIMARY_FAILURES,
            cooldown_seconds=self._COOLDOWN_S,
            jitter_percent=0.0,
            enable_stagger=False,
        )

    def _native_model(self, model: str | None) -> str | None:
        """Map an OpenRouter-prefixed model name to the native provider name.

        E.g. "x-ai/grok-build-0.1" → "grok-build-0.1" when prefix is "x-ai/".
        Returns None when the model doesn't belong to this provider (prefix
        mismatch), so the primary adapter uses its construction-time default.
        """
        if not model or not self._model_prefix:
            return None
        if model.startswith(self._model_prefix):
            return model[len(self._model_prefix) :]
        # Model doesn't belong to this provider — use primary's default
        return None

    @property
    def _primary_has_key(self) -> bool:
        """Check whether the primary adapter has a usable API key."""
        client = getattr(self._primary, "_client", None)
        if client is None:
            return False
        key = getattr(client, "api_key", None)
        return bool(key) and key != "no-key" and key != ""

    @property
    def _secondary_has_key(self) -> bool:
        """Check whether the fallback (OpenRouter) adapter has a usable API key."""
        client = getattr(self._secondary, "_client", None)
        if client is None:
            return False
        key = getattr(client, "api_key", None)
        return bool(key) and key != "no-key" and key != ""

    # ── chat — the core dispatch ──────────────────────────────────

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = "auto",
        response_format: dict[str, Any] | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        # Shared kwargs for both adapters (model is intentionally omitted
        # from primary — it uses the native provider model name).
        shared: dict[str, Any] = {
            "messages": messages,
            "tools": tools,
            "tool_choice": tool_choice,
            "response_format": response_format,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }

        # If no direct key, skip straight to fallback
        if not self._primary_has_key:
            logger.debug("%s: no API key — using OpenRouter fallback", self._label)
            return await self._secondary.chat(model=model, **shared)

        # If the caller requested a model that doesn't belong to this
        # provider, skip the primary entirely — route to OpenRouter which
        # can serve any model.  This prevents e.g. "moonshotai/kimi-k2.7-code"
        # from being sent to the xAI API as "grok-build-0.1".
        if model and self._model_prefix and not model.startswith(self._model_prefix):
            logger.debug(
                "%s: model %s doesn't match prefix %s — routing to OpenRouter",
                self._label,
                model,
                self._model_prefix,
            )
            return await self._secondary.chat(model=model, **shared)

        # Primary circuit breaker: if the direct provider has failed
        # N times consecutively, skip it and go straight to OpenRouter.
        # Prevents cascading latency when a provider is persistently down.
        gate = await self._breaker.evaluate("primary")
        if not gate.allowed:
            logger.warning(
                "%s: primary circuit open (%d consecutive failures) — "
                "routing directly to OpenRouter. Check provider health.",
                self._label,
                gate.failure_count,
            )
            return await self._secondary.chat(model=model, **shared)

        # Try primary (direct provider) — map the OpenRouter-prefixed
        # model name to the native provider name, or use the primary's
        # default_model when no mapping exists.
        primary_kwargs = dict(shared)
        native = self._native_model(model)
        if native:
            primary_kwargs["model"] = native
        try:
            result = await asyncio.wait_for(
                self._primary.chat(**primary_kwargs),
                timeout=self.primary_timeout if self._secondary_has_key else None,
            )
            await self._breaker.record_success("primary")
            if model:
                # The native answer carries a bare id; price and log the id that was asked for.
                result.model = model
            return result
        except Exception as exc:
            # Surface the actual API error for debugging.
            # Logged at INFO (not WARNING) so the executor's trajectory
            # detector doesn't count adapter fallback as a step error.
            err_msg = str(exc)[:300] if str(exc) else "no detail"

            await self._breaker.record_failure("primary")

            # Pre-flight: check if the fallback adapter has a valid key
            # before attempting the call. Avoids masking the primary error
            # with a misleading "401 Unauthorized" from a dead OpenRouter key.
            if not self._secondary_has_key:
                logger.error(
                    "%s: direct call failed AND fallback (OpenRouter) has no valid "
                    "API key. Primary error was: %s: %s",
                    self._label,
                    type(exc).__name__,
                    err_msg,
                )
                raise  # re-raise primary error — fallback is impossible

            # Health-gate: if the fallback has been failing repeatedly,
            # refuse to route further traffic to a dead endpoint.
            fallback_gate = await self._breaker.evaluate("fallback")
            if not fallback_gate.allowed:
                logger.error(
                    "%s: fallback (OpenRouter) has failed %d consecutive times. "
                    "Refusing further fallback — re-raising primary error: %s: %s",
                    self._label,
                    fallback_gate.failure_count,
                    type(exc).__name__,
                    err_msg,
                )
                raise

            logger.info(
                "%s: direct call failed (%s: %s) — falling back to OpenRouter",
                self._label,
                type(exc).__name__,
                err_msg,
            )

        # Fall back to OpenRouter with the caller's model name
        try:
            result = await self._secondary.chat(model=model, **shared)
            await self._breaker.record_success("fallback")
            return result
        except Exception:
            await self._breaker.record_failure("fallback")
            raise
