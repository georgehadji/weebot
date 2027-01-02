"""Factory method mixin for Container — extracted from di.py.

Contains the 23 @staticmethod / instance factory methods that create adapters.
"""

from __future__ import annotations

import logging as _logging
import os as _os
from typing import TYPE_CHECKING

from weebot.application.ports.event_bus_port import EventBusPort
from weebot.application.ports.llm_port import LLMPort
from weebot.application.ports.sandbox_port import SandboxPort
from weebot.application.ports.state_repo_port import StateRepositoryPort
from weebot.application.ports.task_queue_port import TaskQueuePort
from weebot.config.harness.schema import HarnessConfig
from weebot.config.model_refs import MODEL_DI_DEFAULT

if TYPE_CHECKING:
    from weebot.application.agents.dreamer import DreamerAgent
    from weebot.application.agents.retention_agent import RetentionAgent
    from weebot.application.services.code_reviewer_service import CodeReviewerService
    from weebot.application.services.idea_gate import IdeaGate
    from weebot.application.services.mcp_tool_registry_bridge import MCPToolRegistryBridge

logger = _logging.getLogger(__name__)


class FactoriesMixin:
    """Factory methods extracted from Container."""

    @staticmethod
    def _db_backend() -> str:
        """``sqlite`` (default) or ``postgresql``, from WEEBOT_DB_BACKEND."""
        from weebot.config.secret_accessor import SecretAccessor

        return (SecretAccessor.get("WEEBOT_DB_BACKEND") or "sqlite").strip().lower()

    @staticmethod
    def _create_state_repo(db_path: str) -> StateRepositoryPort:
        if FactoriesMixin._db_backend() == "postgresql":
            from weebot.infrastructure.persistence.postgresql.state_repo import (
                PostgreSQLStateRepository,
            )

            return PostgreSQLStateRepository()
        from weebot.infrastructure.persistence.sqlite_state_repo import SQLiteStateRepository

        return SQLiteStateRepository(db_path=db_path)

    def _create_event_bus(self) -> EventBusPort:
        from weebot.infrastructure.event_bus import AsyncEventBus, DurableEventBus
        from weebot.application.ports.event_store_port import EventStorePort
        from weebot.config import feature_flags

        # WEEBOT_EVENT_BUS chooses, not a URL being set: a Valkey URL in the
        # environment for something else must not change where events go (D4).
        if feature_flags.EVENT_BUS == "valkey":
            from weebot.config.secret_accessor import SecretAccessor
            from weebot.infrastructure.events.redis_event_bus import ValkeyEventBus

            url = SecretAccessor.get("WEEBOT_VALKEY_URL") or SecretAccessor.get(
                "WEEBOT_REDIS_URL"
            )
            if not url:
                raise RuntimeError(
                    "WEEBOT_EVENT_BUS=valkey needs WEEBOT_VALKEY_URL (redis://host:6379/0)"
                )
            inner: EventBusPort = ValkeyEventBus(url)
        elif feature_flags.EVENT_BUS == "local":
            inner = AsyncEventBus()
        else:
            raise RuntimeError(f"WEEBOT_EVENT_BUS={feature_flags.EVENT_BUS!r}: use local or valkey")
        return DurableEventBus(inner=inner, event_store=self.get(EventStorePort))

    @staticmethod
    def _create_tracing():
        from weebot.infrastructure.observability.tracing_adapter import TracingAdapter

        return TracingAdapter()

    @staticmethod
    def _create_tool_repo():
        from weebot.infrastructure.persistence.sqlite_tool_repo import SQLiteToolRepository

        return SQLiteToolRepository()

    @staticmethod
    def _create_audit_service():
        from weebot.application.services.audit_service import AuditService

        return AuditService()

    @staticmethod
    def _create_memory_adapter():
        from weebot.infrastructure.persistence.filesystem_memory import FileSystemMemoryAdapter

        return FileSystemMemoryAdapter()

    @staticmethod
    def _create_speech():
        from weebot.config import feature_flags

        if feature_flags.SPEECH_BACKEND == "openrouter":
            from weebot.infrastructure.adapters.speech.openrouter_speech_adapter import (
                OpenRouterSpeechAdapter,
            )

            return OpenRouterSpeechAdapter()
        from weebot.infrastructure.adapters.speech.whisper_adapter import WhisperSpeechAdapter

        return WhisperSpeechAdapter()

    @staticmethod
    def _create_event_store():
        from weebot.infrastructure.event_store import EventStore

        return EventStore()

    @staticmethod
    def _create_sandbox() -> SandboxPort:
        from weebot.infrastructure.sandbox.factory import create_default_sandbox

        return create_default_sandbox()

    def _bounded_llm(self, llm: LLMPort) -> LLMPort:
        """Every LLMPort this container hands out passes through the global pool (ORCH-1).

        The cascade already held the pool; the planner, optimizer, verifiers and
        critics called the port directly and were invisible to it.
        """
        from weebot.application.di.keys import LLM_POOL
        from weebot.application.ports.event_bus_port import EventBusPort
        from weebot.application.strategies.llm_pool import BoundedLLMAdapter

        bus = self._maybe_get(EventBusPort)
        return BoundedLLMAdapter(
            llm,
            self.get(LLM_POOL),
            on_completed=bus.publish_domain_event if bus is not None else None,
        )

    def create_llm_for_model(self, model_id: str) -> LLMPort:
        """A pool-bounded ``LLMPort`` for *model_id* — the public way to get one (WB-02).

        This exists because the CLI used to build its own adapter through
        ``ModelSelectionService.create_llm_adapter``, outside this container. That was a
        second construction site, and ``test_llm_clients_are_built_by_the_factory`` could
        not see it: that gate looks for concrete adapter *classes*, while the CLI path
        went through the factory *function*. So the port reached ``ExecutorAgent``
        unwrapped and its two direct ``chat`` calls (``_tool_executor.py:587``,
        ``_context_compressor.py:246``) escaped ``LLMPool`` entirely.

        Delegates to the per-model factory the SkillOpt mixin already owns rather than
        duplicating it; both mixins are part of this container, and that method already
        applies ``_bounded_llm``.
        """
        return self._create_llm_by_id(model_id)

    def _create_llm(self, default_model: str | None) -> LLMPort:
        from weebot.infrastructure.adapters.llm.adapter_factory import create_adapter
        from weebot.config.model_registry import ModelProvider

        model = default_model or MODEL_DI_DEFAULT
        provider = ModelProvider.from_model_name(model).value
        return self._bounded_llm(create_adapter(provider, model=model))

    def _create_mediator(self):
        return self.build_mediator()

    def _create_task_runner(self):
        from weebot.application.services.task_runner import TaskRunner
        from weebot.application.ports.state_repo_port import StateRepositoryPort
        from weebot.application.ports.event_bus_port import EventBusPort

        from weebot.config.settings import get_settings

        return TaskRunner(
            state_repo=self.get(StateRepositoryPort),
            event_bus=self.get(EventBusPort),
            task_queue=self.get(TaskQueuePort),
            max_concurrent_flows=get_settings().max_concurrent_flows,
            # Lazy: the Mediator's factory resolves TaskRunner, so resolving
            # the builder's collaborators here, at construction, would recurse.
            flow_builder=lambda **kwargs: self.get("create_flow")(**kwargs),
        )

    @staticmethod
    def _create_task_queue() -> TaskQueuePort:
        from weebot.config.feature_flags import WEEBOT_QUEUE_BACKEND as _queue_backend

        if _queue_backend == "redis":
            from weebot.infrastructure.queue.redis_task_queue import RedisTaskQueue

            logger.info("Task queue backend: Redis Streams (durable)")
            return RedisTaskQueue()

        from weebot.infrastructure.queue.in_memory_task_queue import InMemoryTaskQueue

        logger.info("Task queue backend: in-memory (non-durable)")
        return InMemoryTaskQueue()

    @staticmethod
    def _create_steering():
        from weebot.infrastructure.adapters.steering_adapter import InMemorySteeringAdapter

        return InMemorySteeringAdapter()

    @staticmethod
    def _create_tool_discovery():
        from weebot.application.services.tool_registry import RoleBasedToolRegistry
        from weebot.infrastructure.adapters.tool_discovery import ToolDiscoveryAdapter

        return ToolDiscoveryAdapter(RoleBasedToolRegistry())

    @staticmethod
    def _create_rerank_adapter():
        from weebot.infrastructure.adapters.openrouter_rerank_adapter import OpenRouterRerankAdapter

        return OpenRouterRerankAdapter()

    @staticmethod
    def _create_gateway_session_store():
        from weebot.infrastructure.persistence.gateway_session_store import (
            SQLiteGatewaySessionStore,
        )

        return SQLiteGatewaySessionStore()

    def _spillover_kwargs(self) -> dict:
        """`spillover_store` and the tool middleware chain: spillover (H7), then LSP (H20)."""
        from weebot.application.di.keys import LSP
        from weebot.application.middleware.chain import MiddlewareChain
        from weebot.application.ports.spillover_store_port import SpilloverStorePort
        from weebot.application.services.lsp_diagnostics import LspDiagnosticsMiddleware
        from weebot.application.services.spillover import SpilloverMiddleware
        from weebot.config.settings import WORKSPACE_ROOT

        kwargs: dict = {}
        chain = []
        store = self._maybe_get(SpilloverStorePort)
        if store is not None:
            kwargs["spillover_store"] = store
            chain.append(SpilloverMiddleware(store))
        lsp = self.get(LSP)
        if lsp is not None:
            chain.append(LspDiagnosticsMiddleware(lsp, WORKSPACE_ROOT))
        if chain:
            kwargs["middleware_chain"] = MiddlewareChain(chain)
        return kwargs

    @staticmethod
    def _create_lsp():
        """The language-server manager (H20), or None while WEEBOT_LSP_DIAGNOSTICS is off."""
        import os
        from pathlib import Path

        from weebot.config import feature_flags

        if not feature_flags.LSP_DIAGNOSTICS_ENABLED:
            return None
        from weebot.config.secret_accessor import SecretAccessor
        from weebot.config.settings import WORKSPACE_ROOT
        from weebot.infrastructure.lsp.manager import LspManager

        raw = SecretAccessor.get("WEEBOT_LSP_TRUSTED_ROOTS") or ""
        trusted = [Path(p) for p in raw.split(os.pathsep) if p.strip()]
        return LspManager(WORKSPACE_ROOT, trusted)

    def _workspace_checkpoints(self):
        """The shadow-git checkpoint port, or None while WEEBOT_FILE_CHECKPOINTS is off."""
        from weebot.application.ports.workspace_checkpoint_port import WorkspaceCheckpointPort
        from weebot.config.feature_flags import FILE_CHECKPOINTS_ENABLED

        return self._maybe_get(WorkspaceCheckpointPort) if FILE_CHECKPOINTS_ENABLED else None

    def _effect_ledger(self):
        """The outbound-action ledger over the event store, or None without one."""
        from weebot.application.ports.event_store_port import EventStorePort
        from weebot.application.services.effect_ledger import EffectLedger

        store = self._maybe_get(EventStorePort)
        return EffectLedger(store) if store is not None else None

    @staticmethod
    def _create_api_key_store():
        from weebot.infrastructure.security.sqlite_api_key_store import SQLiteApiKeyStore

        return SQLiteApiKeyStore()

    @staticmethod
    def _create_flow_serializer():
        from weebot.application.services.flow_serializer import FlowSerializer

        return FlowSerializer()

    def _create_personality(self):
        from weebot.core.personality_manager import PersonalityManager

        # Resolve SoulProviderPort from the same container instance
        soul = self._maybe_get_str("soul_provider")
        return PersonalityManager(soul_provider=soul)

    @staticmethod
    def _create_soul_provider():
        from weebot.infrastructure.adapters.soul_provider import FileSystemSoulProvider

        return FileSystemSoulProvider()

    def _create_llm_for_role(self, role: str) -> LLMPort:
        """Create an LLMPort for a specific role from ROLE_MODEL_CONFIG.

        Falls back to the default model if the role is not configured.
        """
        from weebot.config.model_refs import ROLE_MODEL_CONFIG, role_primary_model

        # The role cascade, so OLLAMA_ROLES applies here too; a role with no entry keeps
        # falling back to the default model, as before. Free-tier models are skipped: their
        # daily limit would fail the role outright. An Ollama model gets one behind it.
        model = role_primary_model(role) if role in ROLE_MODEL_CONFIG else None
        llm = self._create_llm(model)
        if model is None or not model.startswith("ollama/"):
            return llm
        from weebot.infrastructure.adapters.llm.ollama_adapter import LocalFirstLLM

        return LocalFirstLLM(llm, self._create_llm(role_primary_model(role, local=False)))

    # _create_intent_review_service() and _create_main_review_service() used to
    # live here, behind the "intent_review" and "main_review" bindings. Neither
    # binding was ever resolved: _create_idea_gate below builds its own
    # reviewers on the same role tiers, and PlanningState's in-flow intent
    # check deliberately uses the flow's own model. Removed in phase 2.3.

    def _create_idea_gate(self) -> IdeaGate:
        from weebot.application.services.idea_gate import IdeaGate
        from weebot.application.services.intent_review_service import IntentReviewService
        from weebot.application.services.main_review_service import MainReviewService

        critic_llm = self._create_llm_for_role("critic")
        verifier_llm = self._create_llm_for_role("verifier")
        intent_reviewer = IntentReviewService(llm=critic_llm)
        main_reviewer = MainReviewService(llm=verifier_llm)
        return IdeaGate(intent_reviewer=intent_reviewer, main_reviewer=main_reviewer)

    def _create_dreamer_agent(self) -> DreamerAgent:
        from weebot.application.agents.dreamer import DreamerAgent

        llm = self._create_llm_for_role("dreamer")
        return DreamerAgent(llm=llm, max_contracts=5)

    def _create_code_reviewer(self) -> CodeReviewerService:
        from weebot.application.services.code_reviewer_service import CodeReviewerService

        llm = self._create_llm_for_role("reviewer")
        return CodeReviewerService(llm=llm, timeout_seconds=8.0)

    @staticmethod
    def _create_file_storage():
        from weebot.config.settings import WORKSPACE_ROOT
        from weebot.infrastructure.adapters.file_storage_adapter import LocalFileStorageAdapter

        return LocalFileStorageAdapter(root_dir=WORKSPACE_ROOT)

    def _create_step_evidence_auditor(self):
        from weebot.application.services.step_evidence_auditor import StepEvidenceAuditor
        from weebot.application.ports.file_storage_port import FileStoragePort

        return StepEvidenceAuditor(file_storage=self.get(FileStoragePort))

    def _create_scoring_port(self):
        """PlanOutcomeScorer, or an AnswerScorer over it when WEEBOT_SCORING_MODE names
        an answer scorer for sessions that come with an expected answer."""
        from weebot.config import feature_flags
        from weebot.infrastructure.scoring.plan_outcome_scorer import PlanOutcomeScorer

        mode = feature_flags.SCORING_MODE
        if mode == "plan_outcome":
            return PlanOutcomeScorer()
        from weebot.infrastructure.scoring import (
            ExactMatchScorer,
            ExecutionResultScorer,
            VerifierScorer,
        )
        from weebot.infrastructure.scoring.answer_scorer import AnswerScorer

        builders = {
            "exact": ExactMatchScorer,
            "execution": ExecutionResultScorer,
            "verifier": lambda: VerifierScorer(llm=self._create_llm_for_role("verifier")),
        }
        if mode not in builders:
            raise ValueError(
                f"WEEBOT_SCORING_MODE={mode!r}: use plan_outcome, exact, execution or verifier"
            )
        return AnswerScorer(answer_scorer=builders[mode](), fallback=PlanOutcomeScorer())

    def _create_step_evaluator(self):
        """The per-step progress evaluator, or None while WEEBOT_STEP_EVALUATOR is off."""
        from weebot.config import feature_flags

        if not feature_flags.STEP_EVALUATOR_ENABLED:
            return None
        from weebot.application.services.step_evaluator import LLMStepEvaluator

        return LLMStepEvaluator(llm=self._create_llm_for_role("verifier"))

    def _create_approval_guardian(self):
        """The command guardian (H18c), or None while WEEBOT_APPROVAL_GUARDIAN is off."""
        from weebot.config import feature_flags

        if not feature_flags.APPROVAL_GUARDIAN_ENABLED:
            return None
        from weebot.application.services.llm_guardian import LLMGuardianAdapter

        return LLMGuardianAdapter(llm=self._create_llm_for_role("verifier"))

    @staticmethod
    def _create_workspace_snapshots():
        """LongHorizon-Harness E7b — workspace drift detection for the integrity axis.

        Rooted at WORKSPACE_ROOT (the adapter's default) rather than "." so
        the guard watches the same tree file_editor is confined to.
        """
        from weebot.infrastructure.adapters.workspace_snapshot_adapter import (
            LocalWorkspaceSnapshotAdapter,
        )

        return LocalWorkspaceSnapshotAdapter()

    def _create_retention_agent(self) -> RetentionAgent:
        from weebot.application.agents.retention_agent import RetentionAgent

        llm = self._create_llm_for_role("subagent")
        return RetentionAgent(llm=llm)

    @staticmethod
    def _create_harness_config():
        from pathlib import Path

        from weebot.config.constants import DEFAULT_HARNESS_VERSION

        version = _os.getenv("WEEBOT_HARNESS_VERSION", DEFAULT_HARNESS_VERSION)
        config_path = (
            Path(__file__).resolve().parent.parent.parent / "config" / "harness" / f"{version}.yaml"
        )
        if config_path.exists():
            return HarnessConfig.load(str(config_path))
        return HarnessConfig.default()

    @staticmethod
    def _create_metrics_port():
        """Create a MetricsPort (PrometheusMetricsAdapter)."""
        from weebot.infrastructure.observability.prometheus_adapter import PrometheusMetricsAdapter

        return PrometheusMetricsAdapter()

    # ── MCP Client factories (Track 1 — Hermes Audit) ─────────────

    def _create_mcp_client(self):
        """Create an MCPClientManager from config.

        Reads server configurations from the configured config path.
        Environment variables (``${VAR}``) are expanded per server via
        ``config_loader.expand_env``: an unset one skips only its own server
        (a warning is logged), not every configured one.
        Returns an empty (no-op) manager if no servers are configured.

        Gated behind ``WEEBOT_ENABLE_X_MCP`` — the DI factory returns an
        empty manager unless the flag is explicitly enabled.
        """
        from weebot.infrastructure.mcp.mcp_client_manager import MCPClientManager
        from weebot.infrastructure.mcp.config_loader import expand_env, ConfigError

        # Feature flag: X MCP servers are opt-in
        if _os.environ.get("WEEBOT_ENABLE_X_MCP", "0").strip("\"'") in ("", "0", "false", "False"):
            return MCPClientManager(config={})

        # Try to load server configs from WeebotSettings
        try:
            from weebot.config.settings import get_settings

            settings = get_settings()
            config_path = settings.mcp_servers_config_path
            if config_path:
                import json
                import yaml
                from pathlib import Path

                path = Path(config_path)
                if path.exists():
                    raw = path.read_text(encoding="utf-8")
                    if config_path.endswith((".yaml", ".yml")):
                        servers = yaml.safe_load(raw)
                    else:
                        servers = json.loads(raw)
                    # Expand env vars per server: one unset variable skips
                    # its own server, not every configured one.
                    loaded = {}
                    for name, cfg in (servers or {}).items():
                        try:
                            loaded[name] = expand_env(cfg)
                        except ConfigError as exc:
                            _logging.getLogger(__name__).warning(
                                "MCP server %s not loaded: %s", name, exc
                            )
                    from weebot.application.ports.mcp_sampling_port import CallContext
                    from weebot.application.services.tool_approval import (
                        current_session_id,
                        current_tainted,
                    )

                    return MCPClientManager(
                        config={"mcpServers": loaded},
                        sampling_handler=self._create_mcp_sampling_handler(loaded),
                        call_context=lambda: CallContext(current_session_id(), current_tainted()),
                        elicitation_broker=self._create_mcp_elicitation_broker(loaded),
                    )
                _logging.getLogger(__name__).warning("MCP config %s does not exist", config_path)
        except Exception as exc:
            _logging.getLogger(__name__).warning("Failed to load MCP config from settings: %s", exc)

        return MCPClientManager(config={})

    def _create_mcp_sampling_handler(self, servers: dict):
        """The sampling handler (H12), or None while no configured server enables sampling.

        Built only then so a config that never samples does not need a provider key. It
        answers with the ``subagent`` role's model and charges the calling session's meter.
        """
        if not any(
            isinstance(cfg, dict) and (cfg.get("sampling") or {}).get("enabled")
            for cfg in servers.values()
        ):
            return None
        from weebot.application.di.keys import SESSION_COST_METER
        from weebot.application.services.mcp_sampling_handler import MCPSamplingHandler

        return MCPSamplingHandler(
            llm_provider=self._create_llm_for_role("subagent"),
            cost_meter=self._maybe_get(SESSION_COST_METER),
        )

    @staticmethod
    def _create_mcp_elicitation_broker(servers: dict):
        """The elicitation broker (H12), or None while no configured server enables it."""
        if not any(
            isinstance(cfg, dict) and cfg.get("elicitation_enabled") for cfg in servers.values()
        ):
            return None
        from weebot.application.services.elicitation_broker import ElicitationBroker
        from weebot.application.services.tool_approval import _input

        return ElicitationBroker(ask=_input)

    @staticmethod
    def _create_mcp_tool_retrieval_service(registry):
        """Create the McpToolRetrievalService for scoped MCP tool aggregation (H1).

        Args:
            registry: The concrete ``RoleBasedToolRegistry`` instance that the
                bridge uses.  The retrieval service mutates this same registry
                so scoping affects the active tool set.

        Returns ``None`` when ``mcp_scoped_aggregation`` is disabled so the
        bridge falls back to registering all external tools.
        """
        from weebot.config.settings import get_settings

        settings = get_settings()
        if not settings.mcp_scoped_aggregation:
            return None

        from weebot.config.constants import MCP_DEFAULT_SCOPE_K
        from weebot.infrastructure.adapters.mcp_tool_registry_adapter import (
            RoleBasedToolRegistryAdapter,
        )
        from weebot.infrastructure.adapters.mcp_tool_retrieval_adapter import (
            LocalEmbeddingMcpToolRetrievalAdapter,
        )
        from weebot.application.services.mcp_tool_retrieval_service import McpToolRetrievalService

        registration_adapter = RoleBasedToolRegistryAdapter(registry)
        retrieval_adapter = LocalEmbeddingMcpToolRetrievalAdapter()
        return McpToolRetrievalService(
            retrieval_port=retrieval_adapter,
            registration_port=registration_adapter,
            k=MCP_DEFAULT_SCOPE_K,
        )

    def _create_native_tool_selector(self):
        """Create the NativeToolRetrievalService for scoped native tools (Fix 3).

        Returns ``None`` when ``mcp_scope_native_tools`` is disabled so the
        flow keeps all native tools available (backward-compatible).
        """
        from weebot.config.settings import get_settings

        settings = get_settings()
        if not settings.mcp_scope_native_tools:
            return None

        from weebot.config.constants import MCP_DEFAULT_SCOPE_K
        from weebot.application.services.native_tool_retrieval_service import (
            NativeToolRetrievalService,
        )
        from weebot.infrastructure.adapters.mcp_tool_retrieval_adapter import (
            LocalEmbeddingMcpToolRetrievalAdapter,
        )

        registry = self.get("tool_registry")
        adapter = LocalEmbeddingMcpToolRetrievalAdapter()
        service = NativeToolRetrievalService(
            registry=registry, retrieval_adapter=adapter, k=MCP_DEFAULT_SCOPE_K
        )
        return service

    @staticmethod
    def _create_composite_tool_registry():
        """Create the CompositeToolRegistry for H2 composite MCP tools."""
        from weebot.application.services.composite_tool_registry import CompositeToolRegistry

        return CompositeToolRegistry()

    def _create_tool_registry(self):
        """Create the shared RoleBasedToolRegistry (H1 single source of truth).

        The same registry instance is used by the MCP bridge and by
        PlanActFlow so that scoped retrieval mutations are visible to
        the agent's tool collection on every turn. It carries this
        container's ``tool_wiring``, so every collection built from it gets
        the same collaborators (W5.5).
        """
        from weebot.application.services.tool_registry import RoleBasedToolRegistry

        return RoleBasedToolRegistry(wiring=self.tool_wiring)

    def tool_wiring(self) -> dict:
        """The collaborators every tool collection gets: one place (W5.5).

        Before, each caller repeated them, and one (``mcp_scope``) passed none.
        A tool whose collaborator does not resolve is left out of
        ``collaborators`` and the registry skips it.
        """
        from weebot.application.ports.rerank_port import RerankPort
        from weebot.application.ports.speech_port import SpeechPort
        from weebot.application.ports.syntax_check_port import SyntaxCheckPort
        from weebot.application.ports.tool_repository_port import ToolRepositoryPort
        from weebot.application.services.audit_service import AuditService
        from weebot.application.services.file_state import FileStateRegistry
        from weebot.application.services.kernel_manager import KernelManager
        from weebot.config.constants import DB_SESSIONS_PATH
        from weebot.config.tool_config import ToolConfig
        from weebot.infrastructure.persistence.filesystem_memory import FileSystemMemoryAdapter
        from weebot.infrastructure.persistence.session_search_sqlite import SqliteSessionSearch

        state_repo = self._maybe_get(StateRepositoryPort)
        tool_repo = self._maybe_get(ToolRepositoryPort)
        speech = self._maybe_get(SpeechPort)
        audit = self._maybe_get(AuditService)
        memory = self._maybe_get(FileSystemMemoryAdapter)
        file_state = self._maybe_get(FileStateRegistry)
        wanted = {
            "file_editor": {"file_state": file_state, "syntax": self._maybe_get(SyntaxCheckPort)},
            "ocr": {"vision_llm": self._vision_llm()},
            "audit_session": {"service": audit},
            "knowledge": {"repo": tool_repo},
            "product": {"repo": tool_repo},
            "video_ingest": {"repo": tool_repo},
            "voice_input": {"speech": speech},
            "voice_output": {"speech": speech},
            "persistent_memory": {"memory": memory, "state_repo": state_repo},
            # The tool searches through the port; the SQLite file is the one sessions live in.
            "search_history": {"search": SqliteSessionSearch.at(DB_SESSIONS_PATH)},
        }
        required = {"file_editor": "file_state",
                    "ocr": "vision_llm", "audit_session": "service", "knowledge": "repo",
                    "product": "repo",
                    "video_ingest": "repo", "voice_input": "speech", "voice_output": "speech",
                    "persistent_memory": "memory", "search_history": "search"}
        from weebot.application.ports.event_bus_port import EventBusPort
        from weebot.infrastructure.events.broker_adapter import EventBrokerAdapter

        bus = self._maybe_get(EventBusPort)
        return {
            "state_repo": state_repo,
            # The workflow orchestrator tool's progress events, onto the shared bus.
            "workflow_events": EventBrokerAdapter(bus) if bus is not None else None,
            "browser_factory": self._playwright_adapter,
            "credential_vault": self._create_credential_vault(),
            "kernel_manager": self._maybe_get(KernelManager),
            "rerank": self._maybe_get(RerankPort),
            "tool_config": self._maybe_get(ToolConfig),
            "collaborators": {
                name: kwargs for name, kwargs in wanted.items()
                if kwargs[required[name]] is not None
            },
        }

    @staticmethod
    def _create_credential_vault():
        """The credential vault (H19), or None when no vault file is set or it is invalid."""
        from weebot.config.settings import get_settings

        path = get_settings().credential_vault_path
        if not path:
            return None
        from weebot.config.secret_accessor import SecretAccessor
        from weebot.infrastructure.secrets.resolver import default_sources
        from weebot.infrastructure.secrets.vault import ConfiguredVault

        try:
            sources = default_sources(SecretAccessor.process_environ())
            return ConfiguredVault.from_file(path, sources)
        except (OSError, ValueError) as exc:
            _logging.getLogger(__name__).error("credential vault %s not loaded: %s", path, exc)
            return None

    @staticmethod
    def _playwright_adapter():
        """One Playwright adapter for the registry to share between the browser tools."""
        from weebot.infrastructure.browser.playwright_adapter import PlaywrightAdapter

        return PlaywrightAdapter()

    def _vision_llm(self):
        """The vision model, for `ocr` when Tesseract is not installed (or None)."""
        from weebot.config.model_refs import MODEL_VISION_PRIMARY
        from weebot.config.model_registry import ModelProvider
        from weebot.infrastructure.adapters.llm.adapter_factory import create_adapter

        try:
            provider = ModelProvider.from_model_name(MODEL_VISION_PRIMARY).value
            return self._bounded_llm(create_adapter(provider, model=MODEL_VISION_PRIMARY))
        except Exception as exc:
            logger.debug("No vision LLM for ocr: %s", exc)
            return None

    def _create_mcp_bridge(self):
        """Create an MCPToolRegistryBridge with the MCP client injected.

        Enhancement 3: wires the ``MCPToolSkillIndexer`` when
        ``SEMANTIC_SKILL_RETRIEVAL_ENABLED`` is True, so discovered
        MCP tools are automatically indexed as retrievable skills.

        Enhancement H1: wires ``McpToolRetrievalService`` when scoped
        aggregation is enabled.  The bridge shares the container's
        ``tool_registry`` singleton with PlanActFlow.
        """
        from weebot.application.services.mcp_tool_registry_bridge import MCPToolRegistryBridge

        client = self._maybe_get_str("mcp_client")
        registry = self.get("tool_registry")
        bridge = MCPToolRegistryBridge(mcp_client=client, registry=registry)

        # H1: wire scoped retrieval service (shares the bridge's registry)
        try:
            retrieval_service = self._create_mcp_tool_retrieval_service(registry)
            if retrieval_service is not None:
                bridge.set_retrieval_service(retrieval_service)
                logger.info("MCP bridge: scoped retrieval service wired (H1)")
        except Exception as exc:
            logger.debug("MCP bridge: scoped retrieval service not wired — %s", exc)

        # Enhancement 3: wire skill indexer for MCP-to-skill bridging
        try:
            from weebot.config.learning import SEMANTIC_SKILL_RETRIEVAL_ENABLED

            if SEMANTIC_SKILL_RETRIEVAL_ENABLED:
                from weebot.application.skills.skill_registry import SkillRegistry
                from weebot.application.services.mcp_tool_skill_indexer import MCPToolSkillIndexer

                skill_reg = SkillRegistry()
                skill_reg.load_all()
                indexer = MCPToolSkillIndexer(skill_reg)
                bridge.set_skill_indexer(indexer)
                logger.info("MCP bridge: skill indexer wired (enhancement 3)")
        except Exception as exc:
            logger.debug("MCP bridge: skill indexer not wired — %s", exc)

        return bridge

    def build_mcp_bridge(self) -> MCPToolRegistryBridge:
        """Build and initialize the MCP bridge singleton."""
        bridge = self._maybe_get_str("mcp_bridge")
        if bridge is None:
            bridge = self._create_mcp_bridge()
            self.register_instance("mcp_bridge", bridge)
        return bridge

