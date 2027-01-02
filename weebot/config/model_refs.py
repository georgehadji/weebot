"""Which model serves which role, task and tier: ids only.

This module owns routing. It does not own model facts: price, context window,
modalities and supported parameters come from the generated OpenRouter catalog
(``weebot/config/model_catalog.py``, read through
``weebot.config.model_registry.get_model_config``). Do not quote a token price
or a context size here; it is a second copy that drifts (W6.1).

``openrouter/auto`` is FORBIDDEN. Every text id below must exist in the catalog
(``tests/unit/test_routed_models_exist.py``).

Choice, 2026-12-29: value for money per role, scored on the Artificial Analysis
Intelligence Index and its per-role component (agentic automation, terminal
coding, long-context reasoning, factuality, knowledge work) against cost per
task, at the reasoning effort Weebot sends. Evidence per role:
``tasks/audits/model_routing_2026_12_29.md``. Ids are plain (no ``:thinking``):
that suffix forces ``reasoning_effort="max"`` in OpenAIAdapter, the most
expensive setting, on every call; a plain id runs at the provider's default.
Each role's first fallback comes from another lab, so one outage does not take
a role down.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# ========================================================================
# Executor cascade tiers
# ========================================================================
# User pick 2026-10-23 (the -1017 snapshot); -1214 is the same line, newer.
MODEL_CASCADE_TIER1: str = "deepseek/deepseek-v4.1-flash-1214"
"""Tier 1, the executor workhorse: best agentic-automation score per dollar.
DeepSeek-direct first when DEEPSEEK_API_KEY is set, OpenRouter fallback."""

MODEL_CASCADE_TIER2: str = "meta/muse-ember-1.1"
"""Tier 2, budget fallback from another lab: same index as tier 1, the lowest
cost per task of any model near it, three hosts."""

MODEL_CASCADE_TIER3: str = "openai/gpt-6.1-terra"
"""Tier 3, standard: fast, and far more factual than tiers 1 and 2."""

MODEL_CASCADE_TIER4: str = "openai/gpt-6.2-sol"
"""Tier 4, premium: frontier reasoning at a fraction of the top models' cost."""

MODEL_BUDGET: str = MODEL_CASCADE_TIER2
"""Budget model for non-critical calls (compression, curation, judging):
strict JSON-schema output, and stronger than GPT-6 Luna at a lower token price."""

MODEL_VISION_PRIMARY: str = MODEL_CASCADE_TIER3
"""Vision: image input plus tool use, best MMMU-Pro score per dollar."""

# ========================================================================
# Verbalized Sampling
# ========================================================================
MODEL_VS_CAPABLE: str = MODEL_CASCADE_TIER4
"""VS-capable model: the premium tier. Paper: larger models benefit more."""


def get_vs_model() -> str:
    """Return the single source of truth for the VS-capable model."""
    return MODEL_VS_CAPABLE


# ========================================================================
# Web search — Perplexity Sonar (via OpenRouter)
# ========================================================================
MODEL_SEARCH_PERPLEXITY_SONAR: str = "perplexity/sonar"
"""Web search: search-grounded answers with citations and search_results."""

# ========================================================================
# Role -> model cascade (primary, then fallbacks)
# ========================================================================
# The one role table. It used to be two (`_ROLE_MODEL_CASCADE` for the executor
# cascade, `ROLE_MODEL_CONFIG` for DI's per-role LLMs, the context switcher,
# the role model selector and the harness profile resolver), and the two gave
# `planner`, `executor` and `reviewer` different models.
_DEEPSEEK = MODEL_CASCADE_TIER1
_MUSE = MODEL_CASCADE_TIER2
_TERRA = MODEL_CASCADE_TIER3
_SOL = MODEL_CASCADE_TIER4
_KIMI = "moonshotai/kimi-k3.2-flash"
_SONNET = "anthropic/claude-sonnet-5.6"
_OPUS = "anthropic/claude-opus-5.6"
_HAIKU = "anthropic/claude-haiku-5.5"

# User rule (2026-10-23, widened 2026-12-29): of Claude models, only Opus and
# Sonnet 5.5 or 5.6 and Haiku 5.5; never Fable. Paths that pick from the live list
# (the cascade's rescue, the ACR pool) filter through this. Pinned by
# tests/unit/test_claude_model_rule.py.
_ALLOWED_CLAUDE = re.compile(
    r"^(anthropic/)?claude-((opus|sonnet)-5[.-][56]|haiku-5[.-]5)(:[a-z]+)?$"
)


def claude_model_allowed(model_id: str) -> bool:
    """False only for a Claude model outside the user's allowed set."""
    return "claude" not in model_id.lower() or bool(_ALLOWED_CLAUDE.match(model_id.lower()))


# Evidence for every row: tasks/audits/model_routing_2026_12_29.md.
ROLE_MODEL_CONFIG: dict[str, list[str]] = {
    # Reasoning-heavy, one call per plan: quality per dollar at the top end.
    # Haiku 5.5 first for planner and researcher: billed 2026-12-29 against Sol
    # 6.2, 10/12 vs 6/12 plans and 57/60 vs 60/60 answers at 1/7 to 1/8 the cost.
    "planner": [_HAIKU, _SOL, _KIMI],
    "planner_sub": [_SOL, _DEEPSEEK, _HAIKU],
    # Highest volume: the agentic tool loop.
    "executor": [_DEEPSEEK, _MUSE, _SOL],
    # Sol first: billed 2026-10-23 coding eval, 5 tasks pinned per model, Sol
    # 5/5 in 333 s vs Sonnet 4/5 in 1141 s, at ~1/3 the AA cost per task
    # (tasks/audits/model_routing_2026_10_23.md). Sonnet is fallback 1. Haiku
    # is out: 2/3 in multi-step coding runs (it rewrote a task's input).
    "coder": [_SOL, _SONNET, _KIMI, _DEEPSEEK],
    # Haiku 5.5: 25/32 vs Sol's 28/32 on the billed 2026-12-29 eval (not a
    # significant gap) at ~1/10 the cost. Sol is fallback 1.
    "reviewer": [_HAIKU, _SOL, _KIMI, _OPUS],
    "critic": [_SOL, _OPUS, _KIMI],
    "verifier": [_DEEPSEEK, _MUSE, _HAIKU],
    "researcher": [_HAIKU, _SOL, _KIMI],
    "analyst": [_SOL, _OPUS, _KIMI],
    "dreamer": [_SOL, _DEEPSEEK, _HAIKU],
    # Knowledge work (AA-Briefcase): Kimi scores highest, DeepSeek close at ~1/10 the cost.
    "product_manager": [_DEEPSEEK, _KIMI, _SONNET],
    # Design Arena: DeepSeek level with Sonnet on websites, ahead on web apps.
    "designer": [_DEEPSEEK, _SONNET, _KIMI],
    "documentation": [_MUSE, _DEEPSEEK, _HAIKU],
    "summarizer": [_MUSE, _DEEPSEEK, _HAIKU],
    "automation": [_DEEPSEEK, _MUSE, _KIMI],
    "admin": [_DEEPSEEK, _MUSE, _SOL],
    "subagent": [_MUSE, _DEEPSEEK, _HAIKU],
    "vision": [MODEL_VISION_PRIMARY, _KIMI, _MUSE, _HAIKU],
}

_DEFAULT_ROLE_CASCADE: list[str] = [_DEEPSEEK, _MUSE, _SOL]

# Priced at the top: the ACR bandit explores these less.
PREMIUM_MODELS: frozenset[str] = frozenset({_SOL, _SONNET, _OPUS})


def get_model_cascade_for_role(role: str | None) -> list[str]:
    """Return the model cascade (primary, then fallbacks) for an agent role.

    ``None`` or an unknown role gets the default cascade: workhorse, budget, premium.
    """
    cascade = (
        list(ROLE_MODEL_CONFIG[role])
        if role and role in ROLE_MODEL_CONFIG
        else list(_DEFAULT_ROLE_CASCADE)
    )
    front = [m for m in (_local_model_for_role(role), _free_model_for_role(role)) if m]
    cascade = [*front, *cascade]
    # The user's pick from the UI goes first; everything else stays as its fallback.
    from weebot.config.role_overrides import get_overrides

    chosen = get_overrides().get(role or "")
    if chosen and _local_endpoint_off(chosen):
        logger.warning("%s: skipping the picked model %s, its endpoint is off", role, chosen)
        chosen = None
    return [chosen, *(m for m in cascade if m != chosen)] if chosen else cascade


def _local_endpoint_off(model_id: str) -> bool:
    """True for an ``ollama/`` or ``free/`` id whose endpoint is switched off in settings.

    Nothing routes such an id locally then (``LocalModelRouter`` is not built), so it would
    go to OpenRouter, which does not know it, and cost a failed call every time.
    """
    if model_id.startswith("ollama/"):
        from weebot.config.settings import get_settings

        return not get_settings().ollama_enabled
    if model_id.startswith("free/"):
        from weebot.config.free_models import role_models

        return not role_models()
    return False


def role_primary_model(role: str, *, local: bool = True) -> str | None:
    """The model a single-model caller uses for *role*: its cascade's first non-free entry.

    ``local=False`` skips the Ollama model too: the one to use when that server fails.

    A caller with one model has no fallback, so a free tier's daily limit would fail the
    role outright; free-tier models are skipped here.
    """
    skipped = ("free/",) if local else ("free/", "ollama/")
    return next((m for m in get_model_cascade_for_role(role) if not m.startswith(skipped)), None)


def _local_model_for_role(role: str | None) -> str | None:
    """``ollama/<tag>`` when Ollama is on and *role* is listed in OLLAMA_ROLES, else None.

    The Ollama model goes first and the normal cascade stays behind it, so a stopped server,
    a spent cloud quota or a slow answer falls through to the models used before.
    """
    if not role:
        return None
    from weebot.config.local_models import local_model_id, role_models

    tag = role_models().get(role)
    return local_model_id(tag) if tag else None


def _free_model_for_role(role: str | None) -> str | None:
    """``free/<provider>/<model>`` when WEEBOT_FREE_ROLES lists *role* and its key is set.

    It goes after the Ollama model and before the role's cascade, which stays behind it for
    a 429 or any other failure.
    """
    if not role:
        return None
    from weebot.config.free_models import role_models

    return role_models().get(role)


# Sub-agent model per AgentTier value ("budget", "standard", "premium"), for a
# spec that names no model. AgentTier is a str enum, so its members key this.
SUBAGENT_TIER_MODEL: dict[str, str] = {
    "budget": MODEL_CASCADE_TIER2,
    "standard": MODEL_CASCADE_TIER3,
    "premium": MODEL_CASCADE_TIER4,
}

# ========================================================================
# Task -> model cascade (the context switcher)
# ========================================================================
# Ids only; the per-task price list that used to sit beside these in
# core/model_cascade_config.py was a third copy of catalog prices.
TASK_MODEL_CASCADE: dict[str, list[str]] = {
    "coding": [_DEEPSEEK, _MUSE, _SONNET],
    # Past the long-context threshold: DeepSeek ties Sol on the long-context
    # test at a fraction of the price, with a 1M window.
    "long_context": [_DEEPSEEK, _SOL],
}

# ========================================================================
# DI container + factory defaults
# ========================================================================
MODEL_DI_DEFAULT: str = MODEL_CASCADE_TIER1
MODEL_DI_SKILLOPT: str = MODEL_CASCADE_TIER4

# Per-provider defaults: the model a provider's adapter asks for when the caller
# names none. Each must be a model THAT provider's own API serves, as its bare
# native ID -- the factory strips any `vendor/` prefix, and AnthropicAdapter and
# BrowserTool's ChatOpenAI fallback send the value as-is to api.anthropic.com /
# api.openai.com. The OPENAI and ANTHROPIC values had drifted to
# "moonshotai/kimi-k2.6" and "qwen/qwen3.8-max" in two unrelated cascade
# reorders, so both defaults requested a model their endpoint does not serve.
# Pinned by tests/unit/test_provider_defaults.py.
MODEL_FACTORY_OPENAI: str = "gpt-6.1-terra"
MODEL_FACTORY_ANTHROPIC: str = "claude-sonnet-5-6"  # Anthropic spells versions with dashes
MODEL_FACTORY_DEEPSEEK: str = MODEL_CASCADE_TIER1
MODEL_FACTORY_OPENROUTER: str = MODEL_CASCADE_TIER1

# OpenAIAdapter's own default when constructed directly. "OPENAI" here names the
# OpenAI-compatible protocol, not the vendor: a `vendor/id` default makes the
# adapter pick OpenRouter's base URL, which serves this ID.
MODEL_DEFAULT_OPENAI: str = MODEL_CASCADE_TIER1

# ========================================================================
# Fallback chain
# ========================================================================
# Ten models, eight labs, cheapest first after the workhorse.
MODEL_FALLBACK_OPENROUTER_CHAIN: list[str] = [
    _DEEPSEEK,
    _MUSE,
    "minimax/minimax-m3.1-flash",
    "xiaomi/mimo-v2.6-flash",
    _HAIKU,
    "qwen/qwen3.8-flash",
    _TERRA,
    _KIMI,
    _SOL,
    "deepseek/deepseek-v4-flash",  # previous workhorse, cheapest last resort
]
# For clients that do not talk to OpenRouter (api.openai.com and the like).
MODEL_FALLBACK_NON_OPENROUTER: str = "openai/gpt-6-luna"

# ========================================================================
# CQRS / deprecated
# ========================================================================
MODEL_COMMAND_DEFAULT: str = MODEL_BUDGET
MODEL_DEPRECATED_TOOL_AGENT: str = MODEL_BUDGET

# ========================================================================
# Image and video cascades: use case -> models in order
# ========================================================================
# Ranked on the AA text-to-image and text-to-video arenas against price
# (tasks/audits/model_routing_2026_12_29.md). No test checks these ids against a
# live list: the generated catalog covers text models only. Every OpenRouter image id
# must be listed by GET /api/v1/images/models, every video id by /api/v1/videos/models.
_NANO_BANANA = "google/gemini-nano-banana-3"
_MUSE_IMAGE = "meta/muse-image-2"
_MAI_IMAGE = "microsoft/mai-image-2.7"
_FLUX_IMAGE = "black-forest-labs/flux-3-1-image"
_RECRAFT_VECTOR = "recraft/recraft-v4.1-vector"
# Direct vendor APIs only: skipped without IDEOGRAM_API_KEY / XAI_API_KEY.
_IDEOGRAM = "ideogram/ideogram-v3-turbo"
_GROK_IMAGE = "x-ai/grok-imagine-image-quality"

_MUSE_VIDEO = "meta/muse-video-2"
_GROK_VIDEO = "x-ai/grok-imagine-video-1.5"  # xAI direct when XAI_API_KEY is set

# Price of one image or video request, USD (a video counts as 8 s at 720p). A model not
# listed costs the default for its kind. Conservative on purpose: these feed the session limit.
MEDIA_CALL_USD: dict[str, float] = {
    _NANO_BANANA: 0.035,
    _MUSE_IMAGE: 0.01,
    _MAI_IMAGE: 0.035,
    _FLUX_IMAGE: 0.03,
    _RECRAFT_VECTOR: 0.08,
    "bytedance-seed/seedream-5-5": 0.02,
    _IDEOGRAM: 0.03,
    _GROK_IMAGE: 0.05,
    _MUSE_VIDEO: 0.64,
    _GROK_VIDEO: 2.00,
    "alibaba/happywan": 1.60,
    "bytedance/seedance-2.6": 5.00,
    "heygen/heygen-video-1": 0.32,
    "minimax/hailuo-3-max": 1.28,
}
MEDIA_CALL_USD_DEFAULT: dict[str, float] = {"image": 0.05, "video": 0.50}

IMAGE_CASCADE: dict[str, list[str]] = {
    # Photorealistic, high impact
    "hero": [_NANO_BANANA, _MAI_IMAGE, _FLUX_IMAGE, _GROK_IMAGE],
    "photo": [_NANO_BANANA, _MAI_IMAGE, _FLUX_IMAGE, _GROK_IMAGE],
    # Lettering and vector output
    "logo": [_IDEOGRAM, _RECRAFT_VECTOR, _NANO_BANANA],
    "icon": [_RECRAFT_VECTOR, _MUSE_IMAGE, _NANO_BANANA],
    "text": [_IDEOGRAM, _NANO_BANANA, "bytedance-seed/seedream-5-5"],
    "brand": [_IDEOGRAM, _MAI_IMAGE, _NANO_BANANA],
    "diagram": [_NANO_BANANA, _MUSE_IMAGE, _RECRAFT_VECTOR],
    # Volume: cheapest good model first
    "social": [_MUSE_IMAGE, _NANO_BANANA, _FLUX_IMAGE, _GROK_IMAGE],
    "general": [_NANO_BANANA, _MUSE_IMAGE, _MAI_IMAGE, _GROK_IMAGE],
}

VIDEO_CASCADE: dict[str, list[str]] = {
    "short": [_MUSE_VIDEO, "heygen/heygen-video-1"],
    "cinematic": [_MUSE_VIDEO, "alibaba/happywan", "bytedance/seedance-2.6"],
    "product": [_MUSE_VIDEO, "alibaba/happywan"],
    "brand": [_MUSE_VIDEO, _GROK_VIDEO],
    "general": [_MUSE_VIDEO, "minimax/hailuo-3-max", _GROK_VIDEO],
}


# ========================================================================
# Mixture-of-Agents
# ========================================================================
# Reference models from four labs; the first is also the default aggregator.
MODEL_MOA_REFERENCE: list[str] = [_TERRA, _DEEPSEEK, _MUSE, _HAIKU]


# ═══════════════════════════════════════════════════════════════════════
# Per-Model Harness Resolution
# ═══════════════════════════════════════════════════════════════════════


def sanitize_model_id(model_id: str) -> str:
    """Sanitize a model ID for use as a filename.

    Model IDs from OpenRouter contain ``/`` and sometimes ``:``
    (e.g. ``"z-ai/glm-5.2"`` or ``"deepseek/deepseek-v4-flash:thinking"``).
    These are replaced with ``_`` to produce valid filenames.
    """
    return model_id.replace("/", "_").replace(":", "_")


def get_harness_for_model(model_id: str) -> str:
    """Return the path to the per-model harness config for *model_id*.

    Returns the per-model variant path if it exists; otherwise falls
    back to the default shared harness.  This lets the Self-Harness
    loop tune harnesses independently per model.

    Args:
        model_id: e.g. ``"z-ai/glm-5.2"`` or ``"deepseek/deepseek-v4-flash"``.

    Returns:
        Relative path to the YAML harness config file.
    """
    from pathlib import Path

    safe_name = sanitize_model_id(model_id)
    model_file = Path(f"weebot/config/harness/models/{safe_name}.yaml")
    if model_file.exists():
        return str(model_file)
    from weebot.config.constants import DEFAULT_HARNESS_VERSION

    return f"weebot/config/harness/{DEFAULT_HARNESS_VERSION}.yaml"


# ========================================================================
# Rerank Models (Cohere via OpenRouter — text->rerank modality)
# ========================================================================
# These are NOT chat models. They use a dedicated rerank endpoint
# (POST /rerank) proxied by OpenRouter.  They cannot be called via
# LLMPort.chat().  A dedicated RerankPort + adapter is required.
# See docs/plans/rerank-integration.md for the integration plan.

RERANK_MODEL_PRO: str = "cohere/rerank-4-pro"
"""Cohere Rerank 4 Pro — 32K context, 100+ languages, $0.0025/search.
Best quality. Use for high-value reranking: multi-source research synthesis,
skill retrieval, staged evaluator probe ordering."""

RERANK_MODEL_FAST: str = "cohere/rerank-4-fast"
"""Cohere Rerank 4 Fast — 32K context, 100+ languages, lower latency/cost.
Use for latency-sensitive paths: web search result reordering,
conversation compressor turn selection."""

RERANK_MODEL_FREE: str = "cohere/rerank-4-fast"
"""Cohere Rerank 4 Fast — cheapest paid rerank, 32K context, 100+ languages.
Use for high-throughput, low-criticality paths (search, memory, knowledge graph).
NOTE: Not confirmed against the Cohere-compatible rerank endpoint.  The
adapter falls back to RERANK_MODEL_VERIFIED if this model returns a non-200
response."""

RERANK_MODEL_V35: str = "cohere/rerank-v3.5"
"""Cohere Rerank v3.5 — 4K context, 100+ languages, lowest cost.
Use for high-throughput paths: memory archivist event scoring,
knowledge graph FTS5 result reordering."""

RERANK_MODEL_VERIFIED: str = "cohere/rerank-v3.5"
"""Verified to work with OpenRouter POST /v1/rerank (Cohere-compatible interface).
Fallback model used when the primary rerank model returns a non-200 response.
Identical to RERANK_MODEL_V35 — kept as a separate semantic constant so
infrastructure code can reference the verified-fallback concept explicitly."""


def get_rerank_model_for(use_case: str) -> str:
    """Return the recommended rerank model for a given use case.

    Args:
        use_case: One of 'research', 'search', 'skills', 'memory',
                  'evaluation', 'knowledge'.

    Returns:
        OpenRouter-qualified model ID.
    """
    _rerank_map = {
        "research": RERANK_MODEL_PRO,  # multi-source synthesis — quality matters
        "skills": RERANK_MODEL_PRO,  # BM25 → semantic — quality matters
        "evaluation": RERANK_MODEL_PRO,  # staged evaluator — quality matters
        "search": RERANK_MODEL_FREE,  # web search — high-throughput, free tier
        "compressor": RERANK_MODEL_FREE,  # conversation compressor — high-throughput
        "memory": RERANK_MODEL_FREE,  # memory archivist — high-throughput
        "knowledge": RERANK_MODEL_FREE,  # knowledge graph FTS5 — high-throughput
    }
    return _rerank_map.get(use_case, RERANK_MODEL_FREE)
