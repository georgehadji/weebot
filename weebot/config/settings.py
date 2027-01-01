"""Configuration and constants for weebot Agent."""

import os
from functools import lru_cache
from pathlib import Path
from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Constants - Use environment variable or current working directory.
# These are read with os.getenv once, at import, and are deliberately NOT
# WeebotSettings fields: tools use WORKSPACE_ROOT in class bodies
# (powershell_tool.py) and at module level, so a settings-backed shim would
# validate the whole .env at import. Entry points must load_dotenv() before
# importing weebot (run.py, cli/main.py, run_mcp.py). ICM fix plan W2.4b, option
# (a); passing the workspace to tools through ToolConfig is planned for Wave 5.
# `or`, not a getenv default: a blank `WEEBOT_WORKSPACE=` line in .env must mean "unset".
# resolve(): `WEEBOT_WORKSPACE=.` is a relative root, and no absolute path is inside one,
# so every containment and permission check against it silently stopped matching.
WORKSPACE_ROOT = Path(os.getenv("WEEBOT_WORKSPACE") or os.getcwd()).resolve()
LOGS_DIR = Path(os.getenv("WEEBOT_LOGS_DIR", "logs"))
LOG_FILE = LOGS_DIR / "agent.log"
SESSIONS_DB = os.getenv("WEEBOT_SESSIONS_DB", "./weebot_sessions.db")
MEMORY_DIR = Path(os.getenv("WEEBOT_MEMORY_DIR", str(Path.home() / ".weebot" / "memory")))
PROFILES_DIR = Path(os.getenv("WEEBOT_PROFILES_DIR", "./user_profiles"))
REQUIRED_PATH_PREFIX = str(WORKSPACE_ROOT)
MAX_RETRIES = 3
CONFIRM_DELETE = True
BROWSER_TIMEOUT = 30000  # ms
HEADLESS = False
TEMPERATURE = 0.2


# Ponytail lazy-senior-dev intensities, for every reader of the mode.
PONYTAIL_MODES: frozenset[str] = frozenset({"off", "lite", "full", "ultra"})


class WeebotSettings(BaseSettings):
    """weebot configuration with validation.

    Source priority: .env file > system environment > defaults.
    This ensures the .env file (committed config) takes precedence
    over potentially stale system environment variables.
    """

    model_config = SettingsConfigDict(
        env_file=str(Path(__file__).resolve().parent.parent.parent / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,  # allow both alias and field name for env vars
    )

    @classmethod
    def settings_customise_sources(
        cls, settings_cls, init_settings, env_settings, dotenv_settings, file_secret_settings
    ):
        """Order sources so explicit constructor kwargs always win, then
        .env overrides system environment (the documented intent).

        Init kwargs must rank highest: silently overriding an explicitly
        passed value with a stale .env/env var violates least astonishment
        and breaks explicit construction (e.g. tests, programmatic config).
        Among the ambient sources, .env still takes precedence over system
        environment as originally intended.
        """
        return (
            init_settings,  # constructor kwargs — highest priority
            dotenv_settings,  # .env file — overrides system environment
            env_settings,  # system environment
            file_secret_settings,  # secrets dir
        )

    # AI API Keys (at least one required)
    kimi_api_key: str | None = Field(
        default=None, validation_alias=AliasChoices("KIMI_API_KEY", "MOONSHOT_API_KEY")
    )
    deepseek_api_key: str | None = None
    xai_api_key: str | None = None  # env: XAI_API_KEY
    anthropic_api_key: str | None = None
    openai_api_key: str | None = None
    openrouter_api_key: str | None = None  # env: OPENROUTER_API_KEY

    # Local models served by Ollama (see docs/OLLAMA.md). Off by default: nothing about
    # routing, the catalog or any role cascade changes until OLLAMA_ENABLED is set.
    ollama_enabled: bool = False  # env: OLLAMA_ENABLED
    ollama_base_url: str = "http://localhost:11434/v1"  # env: OLLAMA_BASE_URL
    ollama_model: str = "qwen3:8b"  # env: OLLAMA_MODEL, an `ollama list` tag
    # Must equal the model's real num_ctx. Ollama's /v1 endpoint ignores a per-request
    # num_ctx, so raise it with a Modelfile (deploy/ollama/Modelfile) and set this to match.
    ollama_context_window: int = 4096  # env: OLLAMA_CONTEXT_WINDOW
    # Roles that try an Ollama model first, comma separated; the others never use one.
    # `role` uses OLLAMA_MODEL; `role=tag` picks another, e.g. a cloud tag ending in
    # `-cloud` (runs on Ollama's servers, after `ollama signin`):
    # "summarizer,documentation,verifier=gemma4:31b-cloud".
    ollama_roles: str = "summarizer,documentation"  # env: OLLAMA_ROLES

    # Free-tier providers (weebot/config/free_models.py). Off by default: a role tries one
    # only when WEEBOT_FREE_ROLES lists it and that provider's key is set.
    groq_api_key: str | None = None  # env: GROQ_API_KEY
    gemini_api_key: str | None = None  # env: GEMINI_API_KEY
    # Comma separated `role=provider/model`, e.g. "executor=groq/openai/gpt-oss-120b".
    free_roles: str = Field(default="", alias="WEEBOT_FREE_ROLES")

    # On: a flow swaps its model for the "coding" task cascade's pick by context size, whatever
    # model or role override the run was given. Off: the run keeps the model it was given.
    context_aware_model_selection: bool = Field(
        default=True, alias="WEEBOT_CONTEXT_AWARE_MODEL_SELECTION"
    )

    # Reasoner API Settings
    reasoner_api_url: str = "http://localhost:8003"  # env: REASONER_API_URL
    reasoner_api_key: str | None = None  # env: REASONER_API_KEY
    reasoner_dir: str | None = None  # env: REASONER_DIR

    # Berb Research API Settings
    berb_api_url: str = "http://localhost:8004"  # env: BERB_API_URL
    berb_api_key: str | None = None  # env: BERB_API_KEY
    berb_dir: str | None = None  # env: BERB_DIR

    # Scraper (Spacescraper) API Settings
    scraper_api_url: str = "http://localhost:8000"  # env: SCRAPER_API_URL
    scraper_api_key: str | None = None  # env: SCRAPER_API_KEY
    scraper_dir: str | None = None  # env: SCRAPER_DIR

    # Web API Auth
    weebot_api_key: str | None = None  # env: WEEBOT_API_KEY
    web_require_auth: bool = Field(
        validation_alias=AliasChoices("WEEBOT_WEB_REQUIRE_AUTH", "WEB_REQUIRE_AUTH"),
        default=True,
        description="When True and no weebot_api_key is set, refuse non-loopback requests.",
    )
    openai_api_enabled: bool = Field(
        validation_alias=AliasChoices("WEEBOT_OPENAI_API_ENABLED", "openai_api_enabled"),
        default=False,
        description="Mount the OpenAI-compatible API (/v1/models, /v1/chat/completions, /v1/runs).",
    )
    openai_api_show_steps: bool = Field(
        validation_alias=AliasChoices("WEEBOT_OPENAI_API_SHOW_STEPS", "openai_api_show_steps"),
        default=False,
        description="Add a line per tool call to a streamed chat completion's content.",
    )
    sandbox_egress_proxy: bool = Field(
        validation_alias=AliasChoices("WEEBOT_SANDBOX_EGRESS_PROXY", "sandbox_egress_proxy"),
        default=False,
        description=(
            "Docker sandbox: run a network-cleared call on an internal network whose only "
            "neighbour is a CONNECT allowlist proxy, limited to the hosts the call was cleared for."
        ),
    )
    sandbox_egress_proxy_image: str | None = Field(
        default=None,
        description="Image for the egress proxy container (needs python). Default: the tool image.",
    )
    web_host: str = Field(
        default="127.0.0.1", description="Web API bind address (default loopback for security)."
    )
    webhook_api_key: str | None = Field(
        validation_alias=AliasChoices("WEEBOT_WEBHOOK_API_KEY", "WEBHOOK_API_KEY"),
        default=None, description="Independent API key for the /api/webhook/run endpoint."
    )
    webhook_allow_exec_tools: bool = Field(
        validation_alias=AliasChoices(
            "WEEBOT_WEBHOOK_ALLOW_EXEC_TOOLS", "WEBHOOK_ALLOW_EXEC_TOOLS"
        ),
        default=False,
        description="When True, webhook endpoint may use exec tools (bash, powershell, python_execute).",
    )

    # Discord (optional)
    discord_public_key: str | None = None  # env: DISCORD_PUBLIC_KEY
    discord_bot_token: str | None = None  # env: DISCORD_BOT_TOKEN
    discord_application_id: str | None = None  # env: DISCORD_APPLICATION_ID

    # Notifications (optional)
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    slack_webhook_url: str | None = None

    # Slack gateway (Events API) — required to run weebot from Slack.
    # Distinct from slack_webhook_url above (outbound notifications only).
    slack_bot_token: str | None = None  # env: SLACK_BOT_TOKEN
    slack_signing_secret: str | None = None  # env: SLACK_SIGNING_SECRET

    # WhatsApp gateway (Business Cloud API)
    whatsapp_business_api_token: str | None = None  # env: WHATSAPP_BUSINESS_API_TOKEN
    whatsapp_business_phone_number_id: str | None = None  # env: WHATSAPP_BUSINESS_PHONE_NUMBER_ID
    whatsapp_webhook_verify_token: str | None = None  # env: WHATSAPP_WEBHOOK_VERIFY_TOKEN
    whatsapp_app_secret: str | None = (
        None  # env: WHATSAPP_APP_SECRET (optional, enables signature verification)
    )
    whatsapp_allow_unsigned_webhooks: bool = Field(
        default=False, description="Allow unsigned WhatsApp webhooks (dev only)."
    )

    # Stripe webhook
    stripe_webhook_secret: str | None = None  # env: STRIPE_WEBHOOK_SECRET
    stripe_allow_unsigned_webhooks: bool = Field(
        default=False, description="Allow unsigned Stripe webhooks (dev only)."
    )

    # Signal gateway (signal-cli REST API — requires a local signal-cli instance)
    signal_cli_rest_url: str = "http://localhost:8080"  # env: SIGNAL_CLI_REST_URL
    signal_account_number: str | None = None  # env: SIGNAL_ACCOUNT_NUMBER

    # Email gateway (IMAP polling + SMTP send)
    email_imap_server: str = "imap.gmail.com"  # env: EMAIL_IMAP_SERVER
    email_imap_user: str | None = None  # env: EMAIL_IMAP_USER
    email_imap_password: str | None = None  # env: EMAIL_IMAP_PASSWORD
    email_smtp_server: str = "smtp.gmail.com"  # env: EMAIL_SMTP_SERVER
    email_smtp_port: int = 587  # env: EMAIL_SMTP_PORT
    email_from_address: str | None = None  # env: EMAIL_FROM_ADDRESS
    email_poll_interval_seconds: float = 30.0  # env: EMAIL_POLL_INTERVAL_SECONDS
    email_trusted_authserv_ids: str | None = None  # env: EMAIL_TRUSTED_AUTHSERV_IDS

    # Budget
    daily_ai_budget: float = 10.0

    # SkillHub — remote skill registry index
    skillhub_index_url: str = (
        "https://raw.githubusercontent.com/weebot-community/skillhub/main/index.json"  # env: SKILLHUB_INDEX_URL — JSON index of community-contributed skills
    )

    # awesome-agent-skills — curated GitHub index (heilcheng/awesome-agent-skills)
    awesome_agent_skills_index_url: str = (
        "https://raw.githubusercontent.com/heilcheng/awesome-agent-skills/main/README.md"  # env: AWESOME_AGENT_SKILLS_INDEX_URL
    )

    # Sandbox / code execution
    # env: SANDBOX_MODE — "auto"|"docker_first"|"native"|"docker"|"wsl2".
    # auto: native on Windows, Docker elsewhere. docker_first (ADR-014): Docker
    # when ready and weebot-tool-env is built, else the platform default.
    sandbox_mode: str = "auto"
    # env: SANDBOX_REQUIRE_ISOLATION — refuse sandboxed calls on a backend that
    # cannot enforce network-off, instead of warning (ADR-014). Off by default.
    sandbox_require_isolation: bool = False
    bash_timeout: int = 30  # env: BASH_TIMEOUT
    python_timeout: int = 30  # env: PYTHON_TIMEOUT
    sandbox_max_output_bytes: int = 65_536  # env: SANDBOX_MAX_OUTPUT_BYTES (64 KB)
    sandbox_allow_network: bool = False  # env: SANDBOX_ALLOW_NETWORK

    # Proxy server for browser sessions (e.g. http://127.0.0.1:9081 for Ladder).
    # When set, all Playwright-based browser tools route traffic through this proxy.
    proxy_server: str | None = Field(
        default=None,
        alias="WEEBOT_PROXY_SERVER",
        description="Proxy URL for browser sessions (e.g. http://127.0.0.1:9081 for Ladder).",
    )

    # A running CDP browser to connect to instead of launching Chromium, e.g. Lightpanda
    # (`docker run -d -p 127.0.0.1:9222:9222 lightpanda/browser`). Unset: launch as before.
    browser_cdp_url: str | None = Field(
        default=None,
        alias="WEEBOT_BROWSER_CDP_URL",
        description="CDP endpoint of a browser to connect to (e.g. http://127.0.0.1:9222).",
    )
    # Fail closed: with the CDP url set, an unreachable endpoint or a launch-only option
    # (proxy, headless=False) is an error, not a silent Chromium on the host.
    browser_cdp_fallback: bool = Field(
        default=False,
        alias="WEEBOT_BROWSER_CDP_FALLBACK",
        description="Launch Chromium on the host when the CDP browser is down or cannot serve.",
    )
    browser_cdp_connect_timeout_ms: int = Field(
        default=5000,
        alias="WEEBOT_BROWSER_CDP_CONNECT_TIMEOUT_MS",
        description="Milliseconds to wait for the CDP endpoint before counting it as down.",
    )
    # Off by default: Lightpanda allows one browser context per connection, so sharing needs an
    # endpoint that takes many (for example headless Chrome with --remote-debugging-port).
    browser_cdp_share_connection: bool = Field(
        default=False,
        alias="WEEBOT_BROWSER_CDP_SHARE_CONNECTION",
        description="Pooled sessions share one CDP connection, one context each.",
    )
    browser_cdp_max_connections: int = Field(
        default=0,
        alias="WEEBOT_BROWSER_CDP_MAX_CONNECTIONS",
        description="Most CDP connections the session pool opens at once (0 = no cap).",
    )

    # Tool guard chain (application/services/tool_guards.py). "observe" only
    # records what the chain would decide; "enforce" refuses DENY and asks a
    # human on ASK. ICM fix plan W3.1; flipped to enforce at W3.7 (2026-10-23)
    # after 28 observed runs and the widened Output/ carve-out.
    shell_guard_mode: str = Field(
        default="enforce",
        alias="WEEBOT_SHELL_GUARD_MODE",
        description="Tool guard chain mode: 'observe' (record only) or 'enforce' (refuse).",
    )
    shell_default_ask: str = Field(
        default="observe",
        alias="WEEBOT_SHELL_DEFAULT_ASK",
        description=(
            "Shell commands that match no approval rule and are not plain reads: 'off', "
            "'observe' (log what would ask, then run) or 'enforce' (ask)."
        ),
    )
    auto_approve_local_after_untrusted: bool = Field(
        default=False,
        alias="WEEBOT_AUTO_APPROVE_LOCAL_AFTER_UNTRUSTED",
        description=(
            "Allow statically verified local Python work in Output/ after untrusted reads; "
            "outbound calls and browser page writes still require approval."
        ),
    )
    auto_install_tools: bool = Field(
        default=True,
        alias="WEEBOT_AUTO_INSTALL_TOOLS",
        description=(
            "Let the install_tool tool add a missing dependency from PyPI (wheels only), npm "
            "(no lifecycle scripts) or winget. Every install still asks first; URLs, VCS "
            "specs, local paths and installer scripts are refused."
        ),
    )
    intent_review_timeout_s: float = Field(
        default=30.0,
        gt=0,
        alias="WEEBOT_INTENT_REVIEW_TIMEOUT_S",
        description="Seconds the pre-planning intent review may take; on timeout it fails open.",
    )

    @field_validator("shell_guard_mode")
    @classmethod
    def validate_shell_guard_mode(cls, v: str) -> str:
        normalized = str(v).strip().lower()
        if normalized not in {"observe", "enforce"}:
            raise ValueError(f"shell_guard_mode must be 'observe' or 'enforce', got {v!r}")
        return normalized

    @field_validator("shell_default_ask")
    @classmethod
    def validate_shell_default_ask(cls, v: str) -> str:
        normalized = str(v).strip().lower()
        if normalized not in {"off", "observe", "enforce"}:
            raise ValueError(f"shell_default_ask must be off, observe or enforce, got {v!r}")
        return normalized

    @field_validator("daily_ai_budget")
    @classmethod
    def validate_budget(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("daily_ai_budget must be > 0")
        return v

    @field_validator("bash_timeout", "python_timeout")
    @classmethod
    def validate_timeout(cls, v: int) -> int:
        if v <= 0:
            raise ValueError(
                f"Timeout must be > 0 seconds (got {v}). "
                "Set BASH_TIMEOUT and PYTHON_TIMEOUT to a positive integer."
            )
        return v

    @field_validator("sandbox_mode")
    @classmethod
    def validate_sandbox_mode(cls, v: str) -> str:
        allowed = {"auto", "docker_first", "native", "docker", "wsl2", "modal"}
        if v.lower() not in allowed:
            raise ValueError(
                f"sandbox_mode must be one of {allowed}, got '{v}'. "
                "Set SANDBOX_MODE to 'auto', 'docker_first', 'native', 'docker', 'wsl2' or 'modal'."
            )
        return v.lower()

    @field_validator("sandbox_max_output_bytes")
    @classmethod
    def validate_max_output(cls, v: int) -> int:
        if v < 1024:
            raise ValueError(f"sandbox_max_output_bytes must be >= 1024 bytes (got {v}).")
        return v

    # =======================================================================
    # MCP CLIENT SETTINGS (Track 1 — Hermes Audit)
    # =======================================================================

    # MCP servers are configured via mcp_servers dict (loaded from YAML/JSON).
    # Each key is a server name, value is MCPServerConfig-compatible dict.
    mcp_servers_config_path: str | None = Field(
        default=None,
        description="Path to MCP servers config file (YAML/JSON). If None, no servers.",
    )
    credential_vault_path: str | None = Field(
        default=None,
        description=(
            "Path to the credential vault file (JSON): handles bound to a site origin, with "
            "secret references, never values. If None, the browser has no vault."
        ),
    )
    mcp_token_dir: str = Field(
        default=".weebot/mcp-tokens",
        description="Directory for OAuth token cache (relative to workspace root or absolute).",
    )
    mcp_scoped_aggregation: bool = Field(
        default=True,
        description="Enable per-request scoped retrieval of MCP-bridged external tools.",
    )
    mcp_scope_native_tools: bool = Field(
        default=False,
        description="When True, also scope native tools per query so total tools stay <= 12.",
    )
    mcp_composite_tools_enabled: bool = Field(
        validation_alias=AliasChoices(
            "WEEBOT_MCP_COMPOSITE_TOOLS_ENABLED", "MCP_COMPOSITE_TOOLS_ENABLED"
        ),
        default=True,
        description=(
            "Expose composite workflow tools and hide covered atomic tools " "on the MCP surface."
        ),
    )

    # =======================================================================
    # PONYTAIL MODE (lazy senior dev coding persona)
    # =======================================================================

    ponytail_mode: str = Field(
        validation_alias=AliasChoices("WEEBOT_PONYTAIL_MODE", "PONYTAIL_MODE"),
        default="off", description="Ponytail lazy-senior-dev intensity: off | lite | full | ultra"
    )

    @field_validator("ponytail_mode")
    @classmethod
    def validate_ponytail_mode(cls, v: str) -> str:
        allowed = PONYTAIL_MODES
        normalized = str(v).strip().lower()
        if normalized not in allowed:
            raise ValueError(f"ponytail_mode must be one of {sorted(allowed)}, got {v!r}")
        return normalized

    # =======================================================================
    # GATEWAY SESSION SETTINGS (Track 2 — Hermes Audit)
    # =======================================================================

    gateway_session_ttl_seconds: int = Field(
        validation_alias=AliasChoices(
            "WEEBOT_GATEWAY_SESSION_TTL_SECONDS", "GATEWAY_SESSION_TTL_SECONDS"
        ),
        default=7 * 24 * 60 * 60,  # 7 days
        description="TTL for gateway sessions before auto-close.",
    )
    gateway_max_sessions_per_platform: int = Field(
        validation_alias=AliasChoices(
            "WEEBOT_GATEWAY_MAX_SESSIONS_PER_PLATFORM", "GATEWAY_MAX_SESSIONS_PER_PLATFORM"
        ),
        default=100, description="Max active sessions per platform (0 = unlimited)."
    )
    gateway_auth_enabled: bool = Field(
        validation_alias=AliasChoices("WEEBOT_GATEWAY_AUTH_ENABLED", "GATEWAY_AUTH_ENABLED"),
        default=True,
        description=(
            "Enforce the gateway allowlist (see `python -m cli.main gateway "
            "allowlist`) for inbound Slack/Telegram/Discord messages. Chats "
            "must be allowlisted before the bot will respond to them."
        ),
    )

    # =======================================================================
    # CONTEXT ENGINE SETTINGS (Track 3 — Hermes Audit)
    # =======================================================================

    context_compression_threshold: int = Field(
        default=12000, description="Token count threshold that triggers compression."
    )
    context_compression_target_ratio: float = Field(
        default=0.5,
        description="Target compression ratio (e.g. 0.5 = compress to 50% of threshold).",
    )
    context_compression_protect_last_n: int = Field(
        default=6, description="Preserve the last N messages when compressing."
    )

    # Feature flags (migrated from os.getenv — see Phase 3c)
    # Supported env var names: WEEBOT_PLAN_REVIEW_ENABLED (legacy) or
    # PLAN_REVIEW_ENABLED (current).  populate_by_name=True in model_config
    # ensures both are accepted.
    plan_review_enabled: bool = Field(
        default=True,
        alias="WEEBOT_PLAN_REVIEW_ENABLED",
        description="Enable plan-review pause before execution.",
    )
    cove_enabled: bool = Field(
        default=True, alias="WEEBOT_COVE_ENABLED", description="Enable Chain-of-Verification step."
    )
    cove_max_questions: int = Field(
        default=3,
        alias="WEEBOT_COVE_QUESTIONS",
        description="Max verification questions in CoVE step.",
    )

    # =======================================================================
    # SECURITY SETTINGS (Track 5 — Hermes Audit)
    # =======================================================================

    # =======================================================================
    # SCALABILITY SETTINGS (WP-8 — Hermes Audit)
    # =======================================================================

    llm_max_concurrent_requests: int = Field(
        default=12, ge=1, le=100, description="Max concurrent LLM API requests across all sessions."
    )
    llm_pool_acquire_timeout_s: float = Field(
        default=300.0,
        gt=0,
        description=(
            "Seconds a model call may queue for an LLM concurrency slot before it is "
            "refused with LLMCapacityExhaustedError. Queue time does not count "
            "against the model's own timeout."
        ),
    )
    session_cost_soft_usd: float = Field(
        default=0.50,
        ge=0,
        alias="WEEBOT_SESSION_COST_SOFT_USD",
        description=(
            "Per-session spend (USD) above which the cascade skips PREMIUM models for the "
            "rest of the session. 0 disables. Default is about the measured p99."
        ),
    )
    session_cost_hard_usd: float = Field(
        default=2.50,
        ge=0,
        alias="WEEBOT_SESSION_COST_HARD_USD",
        description=(
            "Per-session spend (USD) at which the flow asks to continue (ADR-013), then ends "
            "as BUDGET_EXCEEDED if refused. 0 disables."
        ),
    )
    max_concurrent_flows: int = Field(
        default=8,
        ge=1,
        le=200,
        description=(
            "Max agent flows running at once in one process. Further sessions wait "
            "for a slot before their flow is built. Default is a starting value, "
            "not a measured one -- tune it against real load."
        ),
    )
    financial_tools_always_ask: bool = Field(
        default=True, description="Financial/payment tools always require user approval."
    )
    financial_tool_patterns: str = Field(
        default="*stripe*,*payment*,*invoice*,*refund*,*payout*,*checkout*,*billing*",
        alias="WEEBOT_FINANCIAL_TOOL_PATTERNS",
        description="Comma-separated globs (case-insensitive) naming financial/payment tools.",
    )
    outbound_tool_patterns: str = Field(
        default=(
            "*schedulepost*,*deletepost*,*publish*,*send_email*,*send_mail*,*send_reply*,"
            "*send_message*,*tweet*,*generate*,*clipping*,"
            # Paid per call (F54): Apify Actor runs, image/video generation, and
            # mixture_of_agents (several model calls at once).
            "apify_*,image_gen,video_gen,mixture_of_agents,install_tool"
        ),
        alias="WEEBOT_OUTBOUND_TOOL_PATTERNS",
        description=(
            "Comma-separated globs (case-insensitive) naming tools that publish, send or "
            "spend (MCP tools are namespaced mcp__<server>__<tool>). They always ask."
        ),
    )
    outbound_ask_in_observe: bool = Field(
        default=True,
        alias="WEEBOT_OUTBOUND_ASK_IN_OBSERVE",
        description="Outbound tools ask through the approval channel even in observe mode.",
    )
    approval_deny_globs: str = Field(
        default="",
        alias="WEEBOT_APPROVAL_DENY_GLOBS",
        description=(
            "Comma-separated globs (case-insensitive) for shell commands that are always "
            "refused, in every approval mode, e.g. 'npm publish*,git push*'. Each glob is "
            "tried against the command and against every part of it (H18 floors)."
        ),
    )
    kernel_rpc_tools: str = Field(
        default="bash,file_editor,web_search",
        alias="WEEBOT_KERNEL_RPC_TOOLS",
        description=(
            "Comma-separated tools that code in a persistent python_execute kernel may call "
            "through the weebot_tools module (H17). Each call passes the same guards and "
            "approval floors as a call the model makes. Empty turns tool calls from code off."
        ),
    )
    secret_redaction_enabled: bool = Field(
        default=True, description="Redact secrets (PANs, API keys) in tool output and logs."
    )
    secret_redaction_entropy_threshold: float = Field(
        default=3.5, description="Shannon entropy threshold for secret detection."
    )

    def validate_at_least_one_key(self) -> None:
        """Raise error if no API keys configured."""
        if not self.available_providers():
            env_names = ", ".join(field.upper() for field in _PROVIDER_KEYS.values())
            stand_ins = ", ".join(self.placeholder_keys())
            raise ValueError(
                "❌ weebot requires at least one AI API key.\n"
                + (f"   Placeholder text instead of a key: {stand_ins}\n" if stand_ins else "")
                + f"   Set one of: {env_names}\n"
                "   in .env file or as environment variables."
            )

    def available_providers(self) -> list[str]:
        """List the AI providers that have a key. The key itself is not tested."""
        return [
            name
            for name, field in _PROVIDER_KEYS.items()
            if getattr(self, field) and not is_placeholder_key(getattr(self, field))
        ]

    def placeholder_keys(self) -> list[str]:
        """Variable names of the provider keys that hold stand-in text, such as REDACTED."""
        return [
            field.upper()
            for field in _PROVIDER_KEYS.values()
            if is_placeholder_key(getattr(self, field))
        ]


_PLACEHOLDER_WORDS = frozenset({"redacted", "placeholder", "changeme", "change-me", "todo", "none"})


def is_placeholder_key(value: str | None) -> bool:
    """True when *value* is text that stands in for a key, such as ``REDACTED`` or ``<your-key>``.

    An exact list on purpose: a real key must never be taken for a placeholder.
    """
    text = (value or "").strip().strip("<>[]*").lower().replace("_", "-")
    return text in _PLACEHOLDER_WORDS or text.startswith(("your-", "sk-your-"))


# Provider name -> WeebotSettings key field. One table for the key check and
# the provider list, so a provider cannot be counted by one and not the other.
_PROVIDER_KEYS: dict[str, str] = {
    "openrouter": "openrouter_api_key",
    "kimi": "kimi_api_key",
    "deepseek": "deepseek_api_key",
    "claude": "anthropic_api_key",
    "openai": "openai_api_key",
    "xai": "xai_api_key",
}


@lru_cache(maxsize=1)
def get_settings() -> WeebotSettings:
    """The process-wide WeebotSettings, built (and .env read) once.

    Production code calls this instead of ``WeebotSettings()``; the count of
    direct constructions is ratcheted by ``scripts/lint_settings_construction.py``.
    A changed ``.env`` takes effect on restart. Tests reset it with
    ``get_settings.cache_clear()`` (autouse fixture in ``tests/conftest.py``).
    """
    return WeebotSettings()


def ensure_workspace() -> None:
    """Ensure workspace and logs directories exist."""
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(exist_ok=True)
