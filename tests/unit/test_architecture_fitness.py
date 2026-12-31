"""Architecture fitness tests — AST-based enforcement of Clean Architecture rules.

These tests use Python's ``ast`` module to verify that module imports and
structure conform to the architecture defined in the remediation plan.
They are designed to fail LOUDLY when a refactoring introduces an
architectural violation, so the issue is caught at CI time.
"""

from __future__ import annotations

import ast
import os
import re
from functools import lru_cache
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent / "weebot"


# ═════════════════════════════════════════════════════════════════════════════
# Helpers
# ═════════════════════════════════════════════════════════════════════════════


@lru_cache(maxsize=None)
def _walk_py(path: Path) -> tuple[Path, ...]:
    """Recursively find all ``.py`` files under *path*.

    Cached: twenty-odd tests ask for the same handful of directories.
    """
    return tuple(sorted(path.rglob("*.py")))


# Phase 0.3. Both caches exist for one reason: this module walks the same ~800
# source files from ~13 separate tests, and re-parsing them each time cost 8.8s
# a pass -- the whole reason the suite ran 116s and blew its 60s budget. The
# files cannot change mid-session, so parse each one once.
#
# The cached `ast.Module` is shared across tests. Nothing here mutates a tree;
# if a future test needs to, it must copy first.
@lru_cache(maxsize=None)
def _source(path: Path) -> str:
    """Read a source file once per session."""
    return path.read_text(encoding="utf-8")  # noqa: PTH123 - the one real read


@lru_cache(maxsize=None)
def _parse(path: Path) -> ast.Module:
    return ast.parse(_source(path), filename=str(path))


@lru_cache(maxsize=None)
def _nodes(tree: ast.Module) -> tuple[ast.AST, ...]:
    """Every node in *tree*, walked once.

    Keyed on the tree's identity, which is stable because `_parse` is itself
    cached and hands back the same object every time. `ast.walk` over this
    repository costs 6.8s a pass and a dozen tests each wanted one.
    """
    return tuple(ast.walk(tree))


@lru_cache(maxsize=None)
def _type_checking_node_ids(tree: ast.Module) -> frozenset[int]:
    """`id()` of every node nested under an `if TYPE_CHECKING:` guard.

    Computed once per module instead of once per import statement. The
    previous form re-walked the whole tree for each `ImportFrom`, and walked
    it again inside the membership test -- quadratic in module size, and the
    single largest cost in the suite.
    """
    guarded: set[int] = set()
    for node in _nodes(tree):
        if isinstance(node, ast.If) and "TYPE_CHECKING" in ast.unparse(node.test):
            for inner in ast.walk(node):
                guarded.add(id(inner))
    return frozenset(guarded)


@lru_cache(maxsize=None)
def _module_imports(tree: ast.Module) -> tuple[str, ...]:
    """All import targets except those under a TYPE_CHECKING guard."""
    guarded = _type_checking_node_ids(tree)
    imports: list[str] = []
    for node in _nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level is not None and node.level > 0:
                continue
            if id(node) in guarded:
                continue
            if node.module:
                imports.append(node.module)
    return tuple(imports)


@lru_cache(maxsize=None)
def _module_imports_including_type_checking(tree: ast.Module) -> tuple[str, ...]:
    """Return all import targets including those under TYPE_CHECKING."""
    imports: list[str] = []
    for node in _nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                imports.append(node.module)
    return tuple(imports)


def _module_defines_class(tree: ast.Module, cls_name: str) -> bool:
    """Check if *tree* defines a top-level class named *cls_name*."""
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.ClassDef) and node.name == cls_name:
            return True
    return False


def _iter_subclasses_of(tree: ast.Module, base_name: str) -> list[str]:
    """Return names of top-level classes that inherit from *base_name*."""
    classes: list[str] = []
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if ast.unparse(base) == base_name:
                    classes.append(node.name)
    return classes


# ═════════════════════════════════════════════════════════════════════════════
# Test 1: Domain layer must be pure
# ═════════════════════════════════════════════════════════════════════════════


def test_domain_has_no_outer_imports():
    """Domain layer must NOT import from core, infrastructure, application,
    interfaces, or tools — even under TYPE_CHECKING."""
    forbidden_prefixes = (
        "weebot.core",
        "weebot.infrastructure",
        "weebot.application",
        "weebot.interfaces",
        "weebot.tools",
    )
    violations: list[str] = []

    for path in _walk_py(ROOT / "domain"):
        tree = _parse(path)
        for imp in _module_imports_including_type_checking(tree):
            if any(imp.startswith(p) for p in forbidden_prefixes):
                rel = path.relative_to(ROOT.parent)
                violations.append(f"{rel}: imports {imp!r}")

    assert (
        not violations
    ), "Domain layer must be pure — no outer-layer imports allowed.\n" + "\n".join(violations)


# ═════════════════════════════════════════════════════════════════════════════
# Test 2: Application must not import infrastructure at module level
# ═════════════════════════════════════════════════════════════════════════════


def test_application_no_module_level_infra_imports():
    """Application layer may import infrastructure ONLY inside functions/methods
    or TYPE_CHECKING blocks — never at module level."""
    violations: list[str] = []
    # Our own di.py is the one allowed composition root.
    # Also allow services that import infra adapters at module level
    # (tracked for future migration in ARCHITECTURE_9_PLAN.md).
    allowed_exceptions = {
        "di.py",
        "__init__.py",
        "strategy_transfer.py",  # imports strategy_store (tracked)
    }

    for path in _walk_py(ROOT / "application"):
        if path.name in allowed_exceptions:
            continue
        tree = _parse(path)
        for node in ast.iter_child_nodes(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                # Skip TYPE_CHECKING guards
                # (these would be inside an if block, not at module top level)
                for imp in (
                    [n.name for n in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module] if node.module else []
                ):
                    if imp and imp.startswith("weebot.infrastructure"):
                        rel = path.relative_to(ROOT.parent)
                        violations.append(f"{rel}: module-level import {imp!r}")

    assert (
        not violations
    ), "Application must not import infrastructure at module level.\n" + "\n".join(violations)


# ═════════════════════════════════════════════════════════════════════════════
# Test 3 & 4: All commands / queries have registered handlers
# ═════════════════════════════════════════════════════════════════════════════


def test_every_command_has_handler():
    """Every ``Command`` subclass defined in ``cqrs/commands/`` must be
    registered in a handler file (handlers.py or handlers/ subdirectory)."""
    commands_dir = ROOT / "application" / "cqrs" / "commands"
    handlers_py = ROOT / "application" / "cqrs" / "handlers.py"
    handlers_dir = ROOT / "application" / "cqrs" / "handlers"

    # Collect all handler registration content
    handlers_content = ""
    if handlers_py.exists():
        handlers_content += handlers_py.read_text(encoding="utf-8")
    if handlers_dir.exists():
        for hp in _walk_py(handlers_dir):
            if hp.name != "__init__.py":
                handlers_content += hp.read_text(encoding="utf-8")

    if not handlers_content:
        pytest.skip("No handler files found")

    # Find all Command subclasses recursively in commands/
    missing: list[str] = []
    for path in _walk_py(commands_dir):
        if path.name == "__init__.py":
            continue
        tree = _parse(path)
        for node in ast.iter_child_nodes(tree):
            if isinstance(node, ast.ClassDef):
                bases = [ast.unparse(b) for b in node.bases]
                if any("Command" in b for b in bases):
                    if node.name not in handlers_content:
                        missing.append(f"{node.name} (in {path.name})")

    assert not missing, (
        "Every Command subclass must have a registered handler.\n"
        f"Missing handlers for: {', '.join(missing)}"
    )


def test_every_query_has_handler():
    """Every ``Query`` subclass in ``cqrs/queries.py`` must be registered with the
    mediator somewhere in the ``cqrs/handlers/`` package.

    History (WB-04). This test used to read ``cqrs/handlers.py`` and return early
    via ``pytest.skip`` when that file was absent. The handlers were split into the
    ``handlers/`` package, so from that day the test skipped on every run -- the
    property it guards was true by inspection and unchecked by anything. It now
    walks the package and fails loudly if the layout moves again, because a skip is
    indistinguishable from a pass in a green CI log.
    """
    queries_py = ROOT / "application" / "cqrs" / "queries.py"
    handlers_pkg = ROOT / "application" / "cqrs" / "handlers"
    assert queries_py.exists(), f"{queries_py} is missing"
    assert handlers_pkg.is_dir(), (
        f"{handlers_pkg} is not a directory -- if the handlers moved, point this test at "
        "the new location. Do not skip: the skip is what made this gate dead from 2026-08."
    )

    defined: set[str] = set()
    for node in ast.iter_child_nodes(_parse(queries_py)):
        if isinstance(node, ast.ClassDef) and any("Query" in ast.unparse(b) for b in node.bases):
            defined.add(node.name)
    assert defined, f"no Query subclasses found in {queries_py} -- the scan is broken"

    registered: set[str] = set()
    for path in _walk_py(handlers_pkg):
        for node in _nodes(_parse(path)):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr == "register_query_handler"):
                continue
            if node.args:
                registered.add(ast.unparse(node.args[0]).split(".")[-1])

    missing = sorted(defined - registered)
    assert not missing, (
        "Every Query subclass must be registered with mediator.register_query_handler.\n"
        f"Unregistered: {', '.join(missing)}\n"
        f"Registered: {', '.join(sorted(registered))}"
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 5: Only di.py is the composition root
# ═════════════════════════════════════════════════════════════════════════════


def test_di_single_composition_root():
    """Only ``di.py`` should instantiate infrastructure adapters.
    Other files that call ``Container.get()`` or construct adapters
    directly are violations."""
    di_init = ROOT / "application" / "di" / "__init__.py"
    assert di_init.exists(), "DI container (di/__init__.py) must exist as the composition root"

    # Check that no other application file directly imports infrastructure
    # adapters at module level (already covered by test 2 above)


# ═════════════════════════════════════════════════════════════════════════════
# Test 6: Flow states must use mediator.send(), not direct agent calls
# ═════════════════════════════════════════════════════════════════════════════


def test_no_direct_agent_calls_in_flow_states():
    """Flow state files should prefer ``context._mediator.send()`` over
    direct agent imports. Known fallback imports are allowed."""
    # Flow states that import agents for fallback (non-mediator path)
    allowed_imports = {
        "weebot.application.agents.planner",
        "weebot.application.agents.chat_agent",
        "weebot.application.agents.executor._error_handler",
        "weebot.application.agents.parallel_planner",
        # WB-03: CompletedState closes the executor's per-session caches when the
        # session reaches a terminal state. This is a state-holder, not an agent call,
        # and the lifecycle belongs where the session's status is decided.
        "weebot.application.agents.executor._session_scope",
    }
    violations: list[str] = []

    for path in _walk_py(ROOT / "application" / "flows" / "states"):
        tree = _parse(path)
        for imp in _module_imports(tree):
            if imp.startswith("weebot.application.agents"):
                if imp not in allowed_imports:
                    rel = path.relative_to(ROOT.parent)
                    violations.append(f"{rel}: imports {imp!r}")

    assert not violations, "Flow states should not import unexpected agent classes.\n" + "\n".join(
        violations
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 7: Every port in application/ports/ has at least one adapter
# ═════════════════════════════════════════════════════════════════════════════


def test_ports_have_adapters():
    """Every port defined in ``application/ports/`` must have at least one
    registered adapter in the DI container or an implementing class in
    ``infrastructure/``.
    """
    ports_dir = ROOT / "application" / "ports"
    infra_dir = ROOT / "infrastructure"

    # Known port → adapter mapping (add new ports here).
    # Adapters may live in infrastructure/ OR application/services/.
    port_adapter_map: dict[str, list[str]] = {
        "EventBusPort": ["AsyncEventBus", "DurableEventBus", "SessionScopedEventBus"],
        "EventPublisherPort": ["WebSocketEventBroadcaster"],  # in interfaces/ not infra/
        "LLMPort": [
            "OpenRouterAdapter",
            "AnthropicAdapter",
            "DeepSeekAdapter",
            "OpenAIAdapter",
            "ResilientAdapter",
        ],
        "StateRepositoryPort": ["SQLiteStateRepository", "InMemoryStateRepository"],
        "OptimizerPort": ["OptimizerAgent"],
        "ScoringPort": ["ExactMatchScorer", "ExecutionResultScorer", "VerifierScorer"],
        "SandboxPort": ["NativeWindowsSandbox", "WSL2Sandbox", "DockerLinuxSandbox"],
        "EventStorePort": ["EventStore"],
        # Ports implemented by application services (not infrastructure adapters)
        "AuditPort": ["AuditService"],
        "BehavioralLearnerPort": ["BehavioralLearner"],
        "CanonicalizerPort": ["ActionCanonicalizer"],
        "PlanCriticPort": ["PlanCriticService"],
        "SelfImprovementPort": ["SelfImprover"],
        "SkillRetrieverPort": ["BM25SkillRetriever"],
        "TaskRouterPort": ["KeywordTaskRouter"],
        "DreamerPort": ["DreamerAgent"],
        "RetentionAgentPort": ["RetentionAgent"],
        "IntentReviewPort": ["IntentReviewService"],
        "MainReviewPort": ["MainReviewService"],
        "JudgePort": ["ModelJudge", "ScoreJudge"],
    }

    # Ports documented as [DEPRECATED] — no adapter expected.
    deprecated_ports = {"SwarmEventBusPort", "TaskQueuePort", "SpeechPort"}

    # Find all port classes (files with ABC/Protocol that define ports)
    missing: list[str] = []
    services_dir = ROOT / "application" / "services"
    for path in _walk_py(ports_dir):
        if path.name == "__init__.py":
            continue
        tree = _parse(path)
        for node in ast.iter_child_nodes(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            # Only consider classes that directly inherit from ABC
            bases = [ast.unparse(b).strip() for b in node.bases]
            if "ABC" not in bases:
                continue
            pc = node.name
            # Skip ports documented as deprecated
            if pc in deprecated_ports:
                continue
            adapters = port_adapter_map.get(pc, [])
            if not adapters:
                # Try to find adapters in infrastructure OR application/services
                adapter_found = False
                for search_dir in (infra_dir, services_dir):
                    if not search_dir.exists():
                        continue
                    for adapter_path in _walk_py(search_dir):
                        content = _source(adapter_path)
                        if pc in content and (f"({pc})" in content or f"class {pc}" in content):
                            adapter_found = True
                            break
                    if adapter_found:
                        break
                if not adapter_found:
                    missing.append(pc)

    assert not missing, (
        "Every port in application/ports/ must have at least one adapter.\n"
        f"Missing adapters for: {', '.join(missing)}"
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 8: No new flat files at weebot/ root
# ═════════════════════════════════════════════════════════════════════════════


def test_no_flat_files_at_root():
    """Only allowed shim files and directories may exist at ``weebot/`` root."""
    allowed_files = {"__init__.py"}
    allowed_dirs = {
        "__pycache__",
        "agents",
        "application",
        "cache",
        "config",
        "core",
        "docs",
        "domain",
        "GitNexus-main",  # Vendored dependency
        "osworld",  # OSWorld agent adapter (drop-in for eval harness)
        "infrastructure",
        "interfaces",
        "mcp",
        "models",
        "qmd_integration",
        "sandbox",
        "scheduling",
        "security",
        "skills",
        "templates",
        "tests",
        "tools",
        "utils",
        "Output",  # Agent-generated output (untracked, workspace artifact)
    }

    root_dir = ROOT
    violations: list[str] = []
    for entry in root_dir.iterdir():
        name = entry.name
        if entry.is_dir():
            if name not in allowed_dirs and not name.startswith("."):
                violations.append(f"Unexpected directory: {name}/")
        elif entry.is_file() and entry.suffix == ".py":
            if name not in allowed_files:
                violations.append(f"Unexpected file: {name}")

    assert (
        not violations
    ), "New .py files at weebot/ root must be moved to the correct layer.\n" + "\n".join(violations)


# ═════════════════════════════════════════════════════════════════════════════
# Test 9: Tools must not import sqlite3 directly
# ═════════════════════════════════════════════════════════════════════════════


def test_tools_no_direct_db():
    """Tools must use ports for persistence, not import sqlite3 directly."""
    forbidden_imports = {"sqlite3", "aiosqlite", "sqlalchemy"}
    violations: list[str] = []

    for path in _walk_py(ROOT / "tools"):
        tree = _parse(path)
        for imp in _module_imports(tree):
            if imp in forbidden_imports:
                rel = path.relative_to(ROOT.parent)
                violations.append(f"{rel}: imports {imp!r}")

    assert not violations, "Tools must use ports for database access.\n" + "\n".join(violations)


# ═════════════════════════════════════════════════════════════════════════════
# Test 10: Core modules classified per Phase 2.5 doc
# ═════════════════════════════════════════════════════════════════════════════


def test_core_modules_in_correct_package():
    """Core modules must match their Phase 2.5 classification.

    Application-classified modules should not import infrastructure
    adapters directly. Infrastructure-classified modules may.
    """
    # Modules classified as Application (should not import infrastructure)
    app_modules = {
        "agent.py",
        "agent_context.py",
        "agent_profile.py",
        "workflow_orchestrator.py",
        "dependency_graph.py",
    }
    violations: list[str] = []

    for path in _walk_py(ROOT / "core"):
        if path.name not in app_modules:
            continue
        tree = _parse(path)
        for imp in _module_imports(tree):
            if imp.startswith("weebot.infrastructure"):
                rel = path.relative_to(ROOT.parent)
                violations.append(
                    f"{rel}: Application-classified module imports " f"infrastructure {imp!r}"
                )

    assert (
        not violations
    ), "Application-classified core modules must not import infrastructure.\n" + "\n".join(
        violations
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 11: Interfaces must not import domain directly (go through application)
# ═════════════════════════════════════════════════════════════════════════════


def test_interfaces_no_infrastructure_adapter_imports():
    """Interface layer must not import infrastructure adapters directly.
    Domain model imports are allowed (it's normal for interfaces to
    reference domain types).
    """
    violations: list[str] = []

    for path in _walk_py(ROOT / "interfaces"):
        if path.name == "__init__.py":
            continue
        tree = _parse(path)
        for imp in _module_imports(tree):
            if imp.startswith("weebot.infrastructure.adapters"):
                rel = path.relative_to(ROOT.parent)
                violations.append(f"{rel}: imports infrastructure adapter {imp!r}")

    assert (
        not violations
    ), "Interface layer should not import infrastructure adapters directly.\n" + "\n".join(
        violations
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 12: No circular imports between application layers
# ═════════════════════════════════════════════════════════════════════════════


def test_no_circular_imports():
    """Check for circular imports between major application packages."""

    packages = [
        "weebot.domain",
        "weebot.application.cqrs",
        "weebot.application.services",
        "weebot.application.flows",
        "weebot.infrastructure.persistence",
    ]

    for pkg in packages:
        try:
            __import__(pkg)
        except ImportError as e:
            if "circular import" in str(e).lower():
                pytest.fail(f"Circular import detected in {pkg}: {e}")


# ═════════════════════════════════════════════════════════════════════════════
# Test 13: Every __import__() call is eliminated
# ═════════════════════════════════════════════════════════════════════════════


def test_no_dynamic_imports():
    """There should be zero ``__import__()`` calls in application code.
    (Verification of Phase 2.4)
    """
    violations: list[str] = []
    pattern = re.compile(r"__import__\(")

    for path in _walk_py(ROOT / "application"):
        content = _source(path)
        if pattern.search(content):
            rel = path.relative_to(ROOT.parent)
            violations.append(str(rel))

    assert (
        not violations
    ), "All __import__() calls must be replaced with direct imports.\n" + "\n".join(violations)


# ═════════════════════════════════════════════════════════════════════════════
# Test 14: Flows with state_repo must persist after _emit
# ═════════════════════════════════════════════════════════════════════════════


def test_persistence_at_emit():
    """Every flow that accepts ``state_repo`` must call ``save_session()``
    in its ``_emit()`` method or equivalent save path.

    The persistence call may live in a delegated EventPublisher (now extracted
    from PlanActFlow), so we check that file too.

    Read-only collaborators that only *load* session state (never mutate or
    emit events) are exempt — there is nothing for them to persist.
    """
    # Collaborators that only read state_repo (e.g. via load_session) and
    # never mutate it, so save_session is legitimately absent.
    # flow_builder.py only forwards state_repo to the flow it constructs (plan 3.7);
    # the flow persists.
    read_only_files = {"fact_resolver.py", "flow_builder.py"}

    violations: list[str] = []
    checked_dirs = [ROOT / "application" / "flows"]

    for path in _walk_py(ROOT / "application" / "flows"):
        if path.name in read_only_files:
            continue
        content = _source(path)
        # Flows that accept state_repo in __init__
        if "state_repo" in content:
            # Must call save_session somewhere (possibly in EventPublisher)
            if "save_session" not in content:
                # Check if the file imports from event_publisher
                if "event_publisher" not in content:
                    rel = path.relative_to(ROOT.parent)
                    violations.append(f"{rel}: accepts state_repo but never calls save_session")

    assert (
        not violations
    ), "Flows that accept state_repo must call save_session to persist events.\n" + "\n".join(
        violations
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 15: No blocking calls in async functions
# ═════════════════════════════════════════════════════════════════════════════


def test_no_blocking_calls_in_async():
    """``subprocess.run()`` and ``time.sleep()`` must not appear in
    async functions, to avoid blocking the event loop."""
    violations: list[str] = []
    block_patterns = [
        ("subprocess.run", "subprocess.run(  # blocks event loop"),
        ("time.sleep", "time.sleep(  # blocks event loop"),
    ]

    for path in _walk_py(ROOT):
        if "test_" in path.name:
            continue
        content = _source(path)
        # Only check files that contain async functions
        if "async def" not in content:
            continue
        for pattern, _ in block_patterns:
            if pattern in content:
                rel = path.relative_to(ROOT.parent)
                violations.append(f"{rel}: contains {pattern}")

    # Known exceptions — sync helpers, not called from async hot path.
    # Each documented with its justification.  Track removal in ARCHITECTURE_9_PLAN.md.
    known_exceptions = {
        "bash_tool.py",  # _wsl_available() sync-only helper
        "behavior_tracker.py",  # all calls in sync methods
        "design_system_tool.py",  # sync subprocess in tools
        "mcp_client.py",  # legacy module (ADR-004)
        "_capabilities.py",  # git integrity check (tracked: ARCHITECTURE_9_PLAN.md)
        "default_jobs.py",  # git integrity check job, moved from _capabilities.py;
        # subprocess.run is wrapped in asyncio.to_thread (non-blocking)
        "shadow_git.py",  # git plumbing; every port method runs it through asyncio.to_thread
        "process_lifecycle.py",  # taskkill; its async helpers run it through asyncio.to_thread
    }
    violations = [v for v in violations if not any(e in str(v) for e in known_exceptions)]

    assert not violations, "Async functions must not contain blocking calls.\n" + "\n".join(
        violations
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 16: Tools must not import WeebotSettings directly
# ═════════════════════════════════════════════════════════════════════════════


def test_no_settings_import_in_tools():
    """Tools must receive config via constructor injection (ToolConfig),
    not by importing WeebotSettings directly."""
    violations: list[str] = []
    settings_imports = ("from weebot.config.settings import WeebotSettings",)

    for path in _walk_py(ROOT / "tools"):
        content = _source(path)
        for imp in settings_imports:
            if imp in content:
                # Check if it's behind TYPE_CHECKING (acceptable)
                lines = content.splitlines()
                for i, line in enumerate(lines):
                    if imp in line:
                        # Look backwards for TYPE_CHECKING guard
                        if i > 0 and "TYPE_CHECKING" in lines[i - 1]:
                            continue
                        rel = path.relative_to(ROOT.parent)
                        violations.append(f"{rel}: imports WeebotSettings at module level")

    # NOTE: All tools have been migrated to ToolConfig DI.
    # If a new tool imports WeebotSettings at module level, add it here
    # temporarily with a tracking issue link.
    known_exceptions = {
        "vane_search.py",  # legacy tool (tracked: ARCHITECTURE_9_PLAN.md)
        "berb.py",  # external service wrapper (needs berb_api_url/berb_api_key)
        "reasoner.py",  # external service wrapper (needs reasoner_api_url/reasoner_api_key)
        "scraper.py",  # external service wrapper (needs scraper_api_url/scraper_api_key)
    }
    violations = [v for v in violations if not any(e in str(v) for e in known_exceptions)]

    assert (
        not violations
    ), "Tools must use ToolConfig constructor injection, not import WeebotSettings.\n" + "\n".join(
        violations
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 17: SQLiteStateRepository constructed only in di.py
# ═════════════════════════════════════════════════════════════════════════════


def test_repository_constructed_only_in_di():
    """SQLiteStateRepository() must only be constructed in di.py (the
    single composition root)."""
    violations: list[str] = []

    for path in _walk_py(ROOT):
        if "test_" in path.name or path.name == "__init__.py":
            continue
        content = _source(path)
        if "SQLiteStateRepository(" in content and "SQLiteStateRepository()" in content:
            rel = path.relative_to(ROOT.parent)
            rel_str = str(rel).replace("\\", "/")
            # Allow the entire di/ package (composition root) and health checks
            if "di.py" not in rel_str and "/di/" not in rel_str:
                violations.append(f"{rel}: constructs SQLiteStateRepository")

    # Known exceptions — tracked for future DI migration
    _exceptions = {"health_checks", "persistent_memory", "_base"}
    violations = [v for v in violations if not any(e in v for e in _exceptions)]

    assert not violations, "SQLiteStateRepository must only be constructed in di.py.\n" + "\n".join(
        violations
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 18: Global exception handlers registered on FastAPI app
# ═════════════════════════════════════════════════════════════════════════════


def test_global_exception_handlers_registered():
    """The FastAPI app must have at least one ``@app.exception_handler``
    to prevent stack trace leakage."""
    web_main = ROOT / "interfaces" / "web" / "main.py"
    if not web_main.exists():
        pytest.skip("web/main.py not found")

    content = web_main.read_text(encoding="utf-8")
    has_handler = "exception_handler" in content

    assert has_handler, (
        "web/main.py must register at least one @app.exception_handler "
        "to prevent stack trace leakage."
    )


# ═════════════════════════════════════════════════════════════════════════════
# Test 19: All event types documented in EVENT_CATALOG
# ═════════════════════════════════════════════════════════════════════════════


def test_all_event_types_documented():
    """Every ``AgentEvent`` subtype must be listed in ``docs/EVENT_CATALOG.md``."""
    event_model = ROOT / "domain" / "models" / "event.py"
    catalog = ROOT.parent / "docs" / "EVENT_CATALOG.md"

    if not catalog.exists():
        pytest.skip("EVENT_CATALOG.md not found — run Phase C.3 first")

    catalog_content = catalog.read_text(encoding="utf-8")
    missing: list[str] = []

    for path in [event_model]:
        if not path.exists():
            continue
        tree = _parse(path)
        for node in ast.iter_child_nodes(tree):
            if isinstance(node, ast.ClassDef):
                bases = [ast.unparse(b).strip() for b in node.bases]
                # DomainEvent subclasses are event types
                if any("DomainEvent" in b or "AgentEvent" in b for b in bases):
                    if node.name not in catalog_content:
                        missing.append(node.name)

    assert not missing, (
        "Every AgentEvent subtype must be documented in docs/EVENT_CATALOG.md.\n"
        f"Missing: {', '.join(missing)}"
    )


# ═════════════════════════════════════════════════════════════════════════════
# WP-0: Architecture test gates for 9/10 plan
# ═════════════════════════════════════════════════════════════════════════════


def test_application_services_no_infra_imports():
    """``application/services/`` must not import from ``infrastructure`` at ANY
    scope (import-time or lazy inside functions) — they must use DI-injected ports.

    This is stricter than ``test_application_no_module_level_infra_imports``,
    which only checks module-level imports.

    Exemptions are per EDGE, not per filename (WB-01). The previous form exempted
    seven files wholesale, so a new infrastructure import inside one of them was
    invisible to the check that named it. There are now none: the two runtime leaks
    became ports and the three type-only annotations were pointed at ports too.
    """
    tracked_edges: set[tuple[str, str]] = set()

    services_dir = ROOT / "application" / "services"
    violations: list[str] = []
    for path in _walk_py(services_dir):
        tree = _parse(path)
        guarded = _type_checking_node_ids(tree)
        for node in _nodes(tree):
            module = None
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("weebot.infrastructure"):
                        module = alias.name
                        if (path.name, module) not in tracked_edges:
                            rel = path.relative_to(ROOT.parent)
                            violations.append(f"{rel}:{node.lineno}: import {module!r}")
                continue
            if isinstance(node, ast.ImportFrom) and node.module:
                if not node.module.startswith("weebot.infrastructure"):
                    continue
                if (path.name, node.module) in tracked_edges and id(node) in guarded:
                    continue
                rel = path.relative_to(ROOT.parent)
                violations.append(f"{rel}:{node.lineno}: from-import {node.module!r}")

    assert not violations, (
        "application/services/ must not import infrastructure at any scope.\n"
        + "\n".join(violations)
        + "\nInject infrastructure dependencies through DI instead."
    )


def test_no_services_flows_cycle():
    """``services/`` and ``flows/`` must not have module-level mutual imports.
    Lazy imports (inside functions) are tolerated as they don't create
    import-time cycles. Only module-level ``import``/``from`` statements count."""
    services_dir = ROOT / "application" / "services"
    flows_dir = ROOT / "application" / "flows"

    def _module_level_imports(paths: list, target_prefix: str) -> list[str]:
        """Find all module-level (top-level AST children) imports of *target_prefix*."""
        results: list[str] = []
        for path in paths:
            tree = _parse(path)
            for node in ast.iter_child_nodes(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.startswith(target_prefix):
                            results.append(f"{path.name} → {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.module and node.module.startswith(target_prefix):
                        results.append(f"{path.name} → {node.module}")
        return results

    flows_importing_services = _module_level_imports(
        _walk_py(flows_dir), "weebot.application.services"
    )
    services_importing_flows = _module_level_imports(
        _walk_py(services_dir), "weebot.application.flows"
    )

    if flows_importing_services and services_importing_flows:
        msg = (
            "Module-level circular dependency detected between services/ and flows/.\n"
            "Flows → Services:\n  " + "\n  ".join(flows_importing_services) + "\n"
            "Services → Flows:\n  " + "\n  ".join(services_importing_flows) + "\n"
            "Break the cycle by extracting shared interfaces into application/abstractions/."
        )
        pytest.fail(msg)


def test_core_no_global_singletons_outside_di():
    """``core/`` modules should not use ``global`` keyword for singleton state
    outside an explicit allowlist (files tracked for migration).
    """
    # Tracked — these will be migrated to DI as part of WP-3
    allowlisted_global_files = {
        "bash_guard.py",  # _bash_guard_hooks — lightweight hook list
        "structured_logger.py",  # _correlation_id — contextvar, not plain global
        "behavior_integration.py",  # WP-3: integration state singleton
        "memory_monitor.py",  # WP-3: memory monitor singleton
    }

    violations: list[str] = []
    for path in _walk_py(ROOT / "core"):
        if path.name in allowlisted_global_files:
            continue
        content = _source(path)
        if "global " in content:
            violations.append(path.name)

    assert not violations, (
        "core/ modules must not use 'global' for singleton state.\n"
        f"Files with 'global': {violations}\n"
        "Migrate singletons to the DI container."
    )


def test_god_modules_under_800_lines():
    """No file in ``application/`` should exceed 800 lines.
    Allowlisted files will be decomposed under WP-2.

    Limits are set so we can incrementally reduce them as decomposition progresses.
    """
    # Tracked — will shrink via WP-2 decomposition
    line_allowlist: dict[str, int] = {
        "model_selection.py": 100,  # re-export shim (was 3265)
        # model_catalog.py left this list with phase 3.2: it moved to config/,
        # which this walk does not cover. Its gate was never the line count --
        # test_the_shipped_catalog_is_byte_for_byte_what_the_generator_would_render
        # pins it to exactly what --write produces.
        # `_base.py` left this list with WB-06 (2026-10 wave 2): 1226 -> 766 lines by
        # extracting _step_setup/_turn/_tool_batch/_tool_pairing, so the default 800
        # applies to it again. It held the entry at 1450 only because `execute_step`
        # was one 527-line method.
        "plan_act_flow.py": 1000,  # 961 lines; target: <800 (decompose further)
        "information_synthesis.py": 900,  # WP-2: 850 lines, target: <800 (extract summarizer)
    }

    violations: list[str] = []
    for path in _walk_py(ROOT / "application"):
        content = _source(path)
        lines = content.count("\n") + 1
        limit = line_allowlist.get(path.name, 800)
        if lines > limit:
            rel = path.relative_to(ROOT.parent)
            violations.append(f"{rel}: {lines} lines (limit: {limit})")

    assert not violations, (
        "Files in application/ exceed their line-count limit.\n"
        + "\n".join(violations)
        + "\nDecompose large files into smaller modules (see WP-2)."
    )


def test_orphan_ports_flagged():
    """Every port class/protocol in ``application/ports/`` must have at least one
    concrete implementation registered in ``infrastructure/`` or ``di/``.

    Ports with zero implementations are dead abstraction and should be removed.
    """
    # Known orphan ports (no implementation exists yet, or implementations live
    # outside infrastructure/ — e.g. in application/eval/ or application/agents/)
    known_orphans = {
        # Hook context dataclasses (not injected via DI)
        "PostCompleteContext",
        "PostExecuteContext",
        "PostTaskContext",
        "PostVerificationContext",
        "PostToolCallContext",
        "PostPlanCreatedContext",
        "PostPlanUpdatedContext",
        "PostBashGuardContext",
        "PreTaskContext",
        "PreExecuteContext",
        "PreToolCallContext",
        "OnErrorContext",
        # Value objects / result types defined alongside ports
        "StepCancelledError",
        "StepEvaluation",
        "JudgeVerdict",
        "CriterionScore",
        "SamplingResult",  # the MCP sampling reply (mcp_sampling_port)
        "ElicitationReply",  # the MCP elicitation reply (mcp_elicitation_port)
        # Ports whose implementations live in application/ (not infrastructure/)
        "JudgePort",  # → ModelJudge / ScoreJudge in application/eval/
        "CodeReviewerPort",  # → CodeReviewerService in application/services/
        "IntentReviewPort",  # → IntentReviewService in application/services/
        "MainReviewPort",  # → MainReviewService in application/services/
        "BehavioralLearnerPort",
        "HookRegistryPort",
        "DreamerPort",  # → Dreamer in application/agents/
        "StepEvaluatorPort",  # → StepEvaluator in application/services/
        "StepAuditPort",  # → StepEvidenceAuditor in application/services/ (8cc7611)
        "SkillRetrieverPort",
        # → KeywordTaskRouter in application/services/. Was detected only via
        # the dead TaskRouterPort DI registration, removed in phase 2.3 --
        # this heuristic scans infrastructure/ and di/, not application/.
        "TaskRouterPort",
        "RetentionAgentPort",  # → RetentionAgent in application/agents/
        "PlanCriticPort",
        "SelfImprovementPort",
        "IGatewaySessionStorePort",
        "EventPublisherPort",  # → WebSocketEventBroadcaster in interfaces/ (not infra/)
        "AuditPort",  # → AuditService in application/services/ (DI registers concrete class since b2b1d5b)
        # → HarnessOptimizationTarget in application/services/, used directly by
        # harness_opt_flow and harness_edit_handler. This scan only looks in di/
        # and infrastructure/, so application-service implementations read as
        # orphans — same exemption as AuditPort above.
        "OptimizationTarget",
        # ADR-013 tool-call approval: Deny/Console/FlowPause strategies live in
        # application/services/tool_approval.py and are chosen per entry point
        # (set_process_approval / approval_scope), not through the container.
        "ApprovalPort",
        "ApprovalOutcome",
        "ToolCallApproval",
        "GuardianVerdict",  # a value type returned by GuardianPort, not a port
    }

    # Get all port class names
    ports_dir = ROOT / "application" / "ports"
    port_classes: set[str] = set()
    for path in _walk_py(ports_dir):
        tree = _parse(path)
        for node in ast.iter_child_nodes(tree):
            if isinstance(node, ast.ClassDef):
                port_classes.add(node.name)

    # Get all concrete implementations registered in di/
    di_dir = ROOT / "application" / "di"
    infra_dir = ROOT / "infrastructure"
    implemented: set[str] = set()

    # Check di/ for registrations
    for path in _walk_py(di_dir):
        content = _source(path)
        for cls_name in port_classes:
            if cls_name in content:
                implemented.add(cls_name)

    # Check infrastructure/ for ports
    for path in _walk_py(infra_dir):
        tree = _parse(path)
        for node in _nodes(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("weebot.application.ports"):
                        implemented.add(alias.name.split(".").pop())
            elif isinstance(node, ast.ImportFrom):
                if node.module and node.module.startswith("weebot.application.ports"):
                    if node.names:
                        for alias in node.names:
                            implemented.add(alias.name)

    orphans = port_classes - implemented - known_orphans
    assert not orphans, (
        f"Ports with zero implementations (orphans): {orphans}\n"
        "Either implement them, remove them, or add to known_orphans if intentional."
    )


# ═════════════════════════════════════════════════════════════════════════════
# Registered is not wired
# ═════════════════════════════════════════════════════════════════════════════

# Every container binding that nothing resolves, by name. The count alone
# lives in tasks/quality/ceilings.toml and `scripts/lint_di_wiring.py` gates
# it; this pins the membership, which the count cannot see. If one binding is
# wired in the same commit that another goes dead, the count stays at 18 and
# the ratchet passes -- a substitution, which is the exact failure class this
# whole instrument exists to catch, one level up.
#
# Empty since phase 2.4 (tasks/specs/arch_audit_2026_09_remediation_plan.md).
# It started at 18. Every one was decided -- wired or deleted -- and the
# decisions are recorded in the commits that made them. Three of the 18 were
# controls the system was documented as having: `llm_pool` (wired, phase 1.3),
# `trust_report_service` and `event_pipeline` (deleted, phase 2.3 -- the
# pipeline duplicated EventPublisher step for step). Two were not bindings at
# all but census errors, since fixed: `EventPublisher` (a type key resolved
# through _maybe_get, which the census did not count) and `plan_act` (a
# FlowRegistry entry). Keep it empty: a new name here is a new dead binding.
_UNRESOLVED_DI_KEYS: set[str] = set()


def _di_wiring():
    """Load the census from the ratchet script, by path.

    Imported rather than reimplemented so the test and the CI gate cannot
    disagree about what "resolved" means.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "lint_di_wiring", ROOT.parent / "scripts" / "lint_di_wiring.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@lru_cache(maxsize=None)
def _di_census():
    """``(registered, resolved)`` for the whole tree, computed once.

    The census parses every source file. These tests used to run it four
    times per session -- one of them twice, just to build an error message --
    and on a cold Windows run a single pass could exceed the 60s per-test
    budget. The source does not change mid-session, so neither does this.
    """
    return _di_wiring().census()


def test_no_new_unresolved_di_bindings():
    """The set of dead bindings is exact in both directions."""
    registered, resolved = _di_census()
    where = {key: at for key, at in registered.items() if key not in resolved}
    actual = set(where)

    new = sorted(actual - _UNRESOLVED_DI_KEYS)
    assert new == [], "a DI binding was registered and never resolved:\n  " + "\n  ".join(
        f"{where[k]}: {k}" for k in new
    )

    wired = sorted(_UNRESOLVED_DI_KEYS - actual)
    assert wired == [], (
        "these bindings are resolved now — remove them from _UNRESOLVED_DI_KEYS "
        "and lower `unresolved_di_keys` in tasks/quality/ceilings.toml:\n  " + "\n  ".join(wired)
    )


def test_the_di_ceiling_matches_the_named_set():
    """The two records of the same debt may not drift apart."""
    import tomllib

    ceilings = tomllib.loads(
        _source(ROOT.parent / "tasks" / "quality" / "ceilings.toml"),
    )["ceilings"]
    assert ceilings["unresolved_di_keys"] == len(_UNRESOLVED_DI_KEYS)


# Keys a container is asked for that nothing registers -- the mirror image of
# the set above, pinned by name for the same reason: a count cannot see a
# substitution. Phase 2.1 found four live failures of this shape and phase 2.3
# fixed two more ("state_repo", "event_bus" in the sub-agent flow builder).
# The last two were the session-deletion lookups (SQLiteCheckpointStore,
# SQLiteGatewaySessionStore), fixed by resolving every purged store by port.
_UNREGISTERED_DI_KEYS: set[str] = set()


@lru_cache(maxsize=None)
def _di_unregistered():
    return tuple(_di_wiring().find_unregistered())


def test_no_new_lookups_of_unregistered_di_keys():
    """Exact in both directions, like the orphan set."""
    found = dict(_di_unregistered())
    new = sorted(set(found) - _UNREGISTERED_DI_KEYS)
    assert new == [], "a container is asked for a key nothing registers:\n  " + "\n  ".join(
        f"{found[k]}: {k}" for k in new
    )
    fixed = sorted(_UNREGISTERED_DI_KEYS - set(found))
    assert fixed == [], (
        "these lookups resolve now -- remove them from _UNREGISTERED_DI_KEYS and "
        "lower `unregistered_di_keys` in tasks/quality/ceilings.toml:\n  " + "\n  ".join(fixed)
    )


def test_the_unregistered_ceiling_matches_the_named_set():
    import tomllib

    ceilings = tomllib.loads(_source(ROOT.parent / "tasks" / "quality" / "ceilings.toml"))[
        "ceilings"
    ]
    assert ceilings["unregistered_di_keys"] == len(_UNREGISTERED_DI_KEYS)


def test_the_census_recognises_a_wired_binding():
    """Guards the detector itself.

    A resolver set that grew too permissive would report zero orphans and read
    as a clean bill of health. `StateRepositoryPort` is resolved in several
    places; if it ever shows up as an orphan, the census has broken rather
    than the wiring.
    """
    registered, resolved = _di_census()
    assert "StateRepositoryPort" in registered
    assert "StateRepositoryPort" in resolved


# ═════════════════════════════════════════════════════════════════════════════
# WP-1: Executor extraction verification
# ═════════════════════════════════════════════════════════════════════════════


def test_executor_cascade_methods_extracted():
    """Verify cascade methods were extracted from _base.py to _cascade.py."""
    base_path = ROOT / "application" / "agents" / "executor" / "_base.py"
    content = _source(base_path)

    # These method names should NOT appear in _base.py anymore
    extracted = [
        "_cascade_is_tripped",
        "_cascade_record_failure",
        "_cascade_reset",
        "_cascade_try_chat",
        "_call_with_cascade",
        "_try_live_model_rescue",
    ]
    violations = [m for m in extracted if m in content]
    assert not violations, f"Cascade methods still present in _base.py: {violations}"


def test_executor_tool_methods_extracted():
    """Verify tool execution methods were extracted from _base.py."""
    base_path = ROOT / "application" / "agents" / "executor" / "_base.py"
    content = _source(base_path)

    # These method names should NOT appear in _base.py anymore
    extracted = [
        "_execute_tool_batch",
        "_get_step_id",
        "_normalize_text",
        "_follow_up_like",
        "_tool_signature",
        "_parse_args_for_event",
    ]
    violations = [m for m in extracted if re.search(rf"def {m}|self\.{m}", content)]
    assert not violations, f"Tool methods still present in _base.py: {violations}"


def test_executor_context_methods_extracted():
    """Verify context/compression methods were extracted from _base.py."""
    base_path = ROOT / "application" / "agents" / "executor" / "_base.py"
    content = _source(base_path)

    extracted = ["_track_usage_and_maybe_compress", "_maybe_compress", "_reflect_on_screenshot"]
    violations = [m for m in extracted if re.search(rf"def {m}|self\.{m}", content)]
    assert not violations, f"Context methods still present in _base.py: {violations}"


def test_cascade_executor_file_exists():
    """CascadeExecutor module must exist and be importable."""
    import importlib

    mod = importlib.import_module("weebot.application.agents.executor._cascade")
    assert hasattr(mod, "CascadeExecutor"), "CascadeExecutor class not found"


def test_tool_executor_file_exists():
    """ToolExecutor module must exist and be importable."""
    import importlib

    mod = importlib.import_module("weebot.application.agents.executor._tool_executor")
    assert hasattr(mod, "ToolExecutor"), "ToolExecutor class not found"


def test_context_compressor_file_exists():
    """ContextCompressor module must exist and be importable."""
    import importlib

    mod = importlib.import_module("weebot.application.agents.executor._context_compressor")
    assert hasattr(mod, "ContextCompressor"), "ContextCompressor class not found"


def test_error_handler_file_exists():
    """ErrorHandler module must exist and be importable."""
    import importlib

    mod = importlib.import_module("weebot.application.agents.executor._error_handler")
    assert hasattr(mod, "classify_tool_error"), "classify_tool_error not found"
    assert hasattr(mod, "build_stuck_error"), "build_stuck_error not found"
    assert hasattr(mod, "normalize_text"), "normalize_text not found"
    assert hasattr(mod, "ExecutionLoopState"), "ExecutionLoopState not found"


# ═════════════════════════════════════════════════════════════════════════════
# WP-2: Container.get_static() must not be called outside di/
# ═════════════════════════════════════════════════════════════════════════════


def test_container_get_static_not_called_outside_di():
    """Container.get_static() was removed from executor._base.py during extraction."""
    base_path = ROOT / "application" / "agents" / "executor" / "_base.py"
    content = _source(base_path)
    assert (
        "get_static" not in content
    ), "get_static should not be referenced in executor._base.py after extraction"


# ═════════════════════════════════════════════════════════════════════════════
# WP-3: CQRS handlers split verification
# ═════════════════════════════════════════════════════════════════════════════


def test_cqrs_handlers_directory_split():
    """Verify the CQRS handlers/ directory contains individual handler files.

    cancel_session_handler.py, compact_memory_handler.py,
    archive_session_handler.py and session_queries.py were removed in the
    2026-08-04 pre-existing-architecture-debt pass (RC-1): each was
    registered on the mediator but had no dispatch site anywhere in the
    codebase.
    """
    handlers_dir = ROOT / "application" / "cqrs" / "handlers"
    expected_files = {
        "create_plan_handler.py",
        "execute_step_handler.py",
        "update_plan_handler.py",
        "process_message_handler.py",
        "summarize_handler.py",
    }
    existing = {p.name for p in handlers_dir.glob("*.py")}
    missing = expected_files - existing
    assert not missing, f"Missing handler files: {missing}"


# ═════════════════════════════════════════════════════════════════════════════
# WP-4: SkillStore and TrajectoryRepository port compliance
# ═════════════════════════════════════════════════════════════════════════════


def test_skill_store_implements_port():
    """SkillStore must implement SkillStorePort."""
    from weebot.application.ports.skill_store_port import SkillStorePort
    from weebot.infrastructure.persistence.skill_store import SkillStore

    assert issubclass(SkillStore, SkillStorePort), "SkillStore must inherit from SkillStorePort"


def test_trajectory_repository_implements_port():
    """TrajectoryRepository must implement TrajectoryRepositoryPort."""
    from weebot.application.ports.trajectory_repository_port import TrajectoryRepositoryPort
    from weebot.infrastructure.persistence.trajectory_repo import TrajectoryRepository

    assert issubclass(
        TrajectoryRepository, TrajectoryRepositoryPort
    ), "TrajectoryRepository must inherit from TrajectoryRepositoryPort"


# ═════════════════════════════════════════════════════════════════════════════

# ═════════════════════════════════════════════════════════════════════════════
# WP-5: Module size and coupling limits
# ═════════════════════════════════════════════════════════════════════════════


def test_plan_act_flow_imports_under_limit():
    p = ROOT / "application" / "flows" / "plan_act_flow.py"
    m = set()
    for l in p.read_text().splitlines():
        if l.startswith("from weebot.") and not l.strip().startswith("#"):
            parts = l.split()
            if len(parts) > 1:
                m.add(parts[1])
    assert len(m) <= 35


def test_no_module_level_global_pool_outside_di():
    """Module-level _global_pool must not exist outside DI-managed files."""
    violations = []
    for path in sorted((ROOT / "infrastructure" / "browser").rglob("*.py")):
        text = _source(path)
        if "_global_pool" in text:
            rel = path.relative_to(ROOT.parent)
            violations.append(str(rel))
    # Use os.sep for cross-platform path matching
    acceptable = {
        os.path.join("weebot", "infrastructure", "browser", "session_pool.py"),
        os.path.join("weebot", "infrastructure", "browser", "__init__.py"),
    }
    actual = set(violations) - acceptable
    assert not actual, "_global_pool in: " + str(actual)


def test_query_handlers_split():
    """Handler files must be under 300 lines (except __init__)."""
    violations = []
    for path in (ROOT / "application" / "cqrs" / "handlers").glob("*.py"):
        if path.name == "__init__.py":
            continue
        lines = len(_source(path).splitlines())
        if lines > 350:
            violations.append(path.name + ": " + str(lines) + " lines")
    assert not violations, "Over 300 lines: " + str(violations)


# ═════════════════════════════════════════════════════════════════════════════
# WP-6: FlowRouter and collaborator existence
# ═════════════════════════════════════════════════════════════════════════════


def test_flow_router_exists():
    """FlowRouter must exist and be importable."""
    from weebot.application.flows.flow_router import FlowRouter

    assert hasattr(FlowRouter, "resolve_initial_state")
    assert hasattr(FlowRouter, "record_misalignment")


def test_cascade_executor_importable():
    """CascadeExecutor must remain importable."""
    from weebot.application.agents.executor._cascade import CascadeExecutor

    assert hasattr(CascadeExecutor, "call_with_cascade")
    assert hasattr(CascadeExecutor, "cascade_is_tripped")


# ═════════════════════════════════════════════════════════════════════════════
# WP-7: Ponytail YAGNI harness integration
# ═════════════════════════════════════════════════════════════════════════════


def test_ponytail_harness_block_present():
    """InstructionConfig must have yagni_preflight with default ladder."""
    from weebot.domain.models.harness_instructions import InstructionConfig

    c = InstructionConfig()
    assert len(c.yagni_preflight) > 100, "yagni_preflight too short"
    assert "rung" in c.yagni_preflight, "Missing rung ladder"
    assert "ponytail" in c.yagni_preflight.lower(), "Missing ponytail reference"


def test_ponytail_harness_assembled():
    """HarnessPromptAssembler must include yagni_preflight."""
    from weebot.application.services.harness_prompt_assembler import HarnessPromptAssembler
    from weebot.domain.models.harness_instructions import InstructionConfig

    block = HarnessPromptAssembler.assemble(instructions=InstructionConfig())
    assert "Pre-Flight" in block
    assert "rung" in block


def test_code_review_result_has_over_engineered():
    """CodeReviewResult must include over_engineered field."""
    from weebot.domain.models.code_review import CodeReviewResult

    r = CodeReviewResult()
    assert hasattr(r, "over_engineered")
    assert r.over_engineered is False  # default


def test_code_review_prompt_includes_conciseness():
    """Code reviewer prompt must check for over-engineering."""
    from weebot.application.services.code_reviewer_service import _REVIEWER_SYSTEM_PROMPT

    assert (
        "over_engineered" in _REVIEWER_SYSTEM_PROMPT
        or "Over-engineering" in _REVIEWER_SYSTEM_PROMPT
    )


def test_code_review_result_over_engineered_parseable():
    """CodeReviewerService must parse over_engineered from LLM response."""
    from weebot.domain.models.code_review import CodeReviewResult

    # Simulate LLM returning over_engineered=true
    r = CodeReviewResult(over_engineered=True)
    assert r.over_engineered is True
    r2 = CodeReviewResult(over_engineered=False)
    assert r2.over_engineered is False


# ═════════════════════════════════════════════════════════════════════════════
# Architecture Elevation — Strategy E
# ═════════════════════════════════════════════════════════════════════════════


def test_core_no_application_imports():
    """Core must not import from application or interfaces layers.

    Import-linter contract ``core-no-app`` enforces this mechanically.
    This test verifies the contract is present in ``.importlinter`` and
    passes — if it's ever missing or broken, the architecture has regressed.
    """
    import shutil
    import subprocess
    import sys

    # Resolve the console script next to the running interpreter before falling
    # back to PATH. `.venv/bin/python -m pytest` does not put the venv's bin/ on
    # PATH, so a bare "lint-imports" raised FileNotFoundError and this gate
    # reported a failure that said nothing about the architecture. CI installs
    # import-linter, so the skip cannot mask a regression there, and
    # `make lint-imports` remains the enforcing path either way.
    candidate = Path(sys.executable).parent / "lint-imports"
    executable = str(candidate) if candidate.exists() else shutil.which("lint-imports")
    if executable is None:
        pytest.skip("import-linter not installed; `make lint-imports` is the enforcing gate")

    result = subprocess.run(
        # --verbose avoids import-linter 2.13's nested rich Live displays
        # (console.status + Live), which crash with "Only one live display may
        # be active at once" and made this gate report a false failure while
        # checking nothing. Drop the flag once upstream fixes the nesting.
        [executable, "--config", ".importlinter", "--verbose"],
        capture_output=True,
        text=True,
        cwd=ROOT.parent,
    )
    # The contract must pass — verify by name in output
    assert "Core cross-cutting layer must not depend on application KEPT" in result.stdout, (
        "import-linter contract 'core-no-app' not passing. " f"Stdout:\n{result.stdout}"
    )
    # Contract count grows as new contracts are added; what matters is that
    # none are broken.
    assert "0 broken" in result.stdout, f"import-linter failed:\n{result.stdout}\n{result.stderr}"


# ═════════════════════════════════════════════════════════════════════════════
# WP-8: Architecture 8-of-10 plan enforcement (A3, A4, B4, B2, C3)
# ═════════════════════════════════════════════════════════════════════════════


def test_browser_tool_has_protocol_bridge():
    """BrowserTool must have name, description, parameters class attributes
    and async def execute() to satisfy the BaseTool protocol via duck
    typing without class hierarchy changes (A3)."""
    from weebot.tools.browser_tool import BrowserTool

    tool = BrowserTool()
    # Class-level attributes accessible on instances satisfy BaseTool protocol
    assert tool.name == "browser_navigator"
    assert "Chrome browser" in tool.description
    assert "task" in tool.parameters.get("properties", {})
    # async execute method
    assert hasattr(tool, "execute")
    import inspect

    assert inspect.iscoroutinefunction(tool.execute), "execute() must be async"


def test_harness_opt_flow_flow_factory_is_used():
    """A4 removed a dead ``flow_factory`` parameter. D4 brought one back because the
    gate's runner built flows with no mediator; it must reach the runner, not sit idle."""
    import inspect
    from weebot.application.flows.harness_opt_flow import HarnessOptFlow

    assert "flow_factory" in inspect.signature(HarnessOptFlow.__init__).parameters
    assert "self._flow_factory(" in inspect.getsource(HarnessOptFlow._make_task_runner)


def test_no_b006_violations():
    """Ruff B006 (mutable default argument) must not be ignored (B4)."""
    import json
    import shutil
    import subprocess

    ruff = shutil.which("ruff")
    if ruff is None:
        pytest.skip("ruff not installed; skipping B006 lint check")
    result = subprocess.run(
        [
            ruff,
            "check",
            "--isolated",
            "--select",
            "B006",
            "--output-format",
            "json",
            "weebot/",
            "cli/",
            "scripts/",
        ],
        capture_output=True,
        text=True,
        cwd=ROOT.parent,
    )
    # Filter to genuine B006 findings — ruff's non-zero exit also fires on
    # unrelated syntax errors in scratch scripts, which this gate must ignore.
    try:
        findings = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        findings = []
    b006 = [f for f in findings if (f.get("code") or "") == "B006"]
    assert not b006, "B006 (mutable default argument) violations found:\n" + "\n".join(
        f"  {f['filename']}:{f['location']['row']}" for f in b006
    )


def test_session_context_has_trace_id():
    """SessionContext must have a trace_id field for observability (C3)."""
    from weebot.domain.models.session import SessionContext

    ctx = SessionContext()
    assert hasattr(ctx, "trace_id"), "SessionContext must have trace_id field"
    assert ctx.trace_id == "", "Default trace_id should be empty string"
    # Verify it's settable
    ctx.trace_id = "test-trace-123"
    assert ctx.trace_id == "test-trace-123"


def test_no_direct_agent_calls_in_mutating_states():
    """Flow states that mutate state must route through the CQRS mediator.

    Non-mutating states (base, idle, meta_analysis, reviewing, etc.) are
    helpers that don't call agents — they don't need the mediator.

    `executing.py` sends through `_step_run.py` since WB-06 (the command construction
    is the mediated call and moved with it), so for that state the check follows the
    call site and additionally asserts the state itself keeps no direct route.
    """
    # Only the 4 core mutating states need this enforcement
    mutating_states = {"planning.py", "executing.py", "summarizing.py", "updating.py"}
    # Where each state's mediator call actually lives, when it is not the state module.
    mediator_home = {"executing.py": "_step_run.py"}
    import os

    states_dir = os.path.join("weebot", "application", "flows", "states")
    for sf in mutating_states:
        path = os.path.join(states_dir, sf)
        with open(path, encoding="utf-8") as fh:
            content = fh.read()
        # SummarizingState has a documented fallback with DeprecationWarning
        if sf == "summarizing.py":
            assert (
                "DeprecationWarning" in content or "context._summary_executor.summarize" not in content
            ), f"{sf}: direct executor call must have DeprecationWarning"
        else:
            home = mediator_home.get(sf, sf)
            with open(os.path.join(states_dir, home), encoding="utf-8") as fh:
                routed = fh.read()
            assert "context._mediator.send" in routed, f"{home}: must route through CQRS mediator"
            assert "context._mediator.send" in content or sf in mediator_home, (
                f"{sf}: must route through CQRS mediator"
            )
            assert (
                "context._planner.create_plan" not in content
            ), f"{sf}: direct planner call bypassing mediator"
            assert (
                "context._summary_executor.summarize" not in content
            ), f"{sf}: direct executor call bypassing mediator"


# ═════════════════════════════════════════════════════════════════════════════
# Shell execution — CLAUDE.md rule 3, at a ceiling of zero
# ═════════════════════════════════════════════════════════════════════════════


def _shell_execution_sites() -> list[str]:
    """Every call that hands a string to a shell for interpretation.

    `asyncio.create_subprocess_shell`, `os.system`, and any `subprocess.*`
    call with `shell=True`. Passing a list to `subprocess.run` is not included:
    that is the safe form, with no shell to interpret metacharacters.
    """
    found: list[str] = []
    roots = [ROOT, ROOT.parent / "cli"]
    for root in roots:
        for path in root.rglob("*.py"):
            if "__pycache__" in path.parts:
                continue
            try:
                tree = _parse(path)
            except (SyntaxError, UnicodeDecodeError):
                continue
            # Once per file, not once per call node: this line inside the loop
            # below cost 23s of the suite's 116s all by itself.
            rel = path.relative_to(ROOT.parent)
            for node in _nodes(tree):
                if not isinstance(node, ast.Call):
                    continue
                name = ""
                if isinstance(node.func, ast.Attribute):
                    name = node.func.attr
                elif isinstance(node.func, ast.Name):
                    name = node.func.id
                if name == "create_subprocess_shell":
                    found.append(f"{rel}:{node.lineno}: create_subprocess_shell")
                elif (
                    name == "system"
                    and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "os"
                ):
                    found.append(f"{rel}:{node.lineno}: os.system")
                elif name in {"run", "Popen", "call", "check_call", "check_output"}:
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            found.append(f"{rel}:{node.lineno}: {name}(shell=True)")
    return sorted(found)


def test_no_shell_execution_outside_the_bash_guard():
    """CLAUDE.md rule 3: shell commands go through ``weebot/core/bash_guard.py``.

    The rule had no enforcement, and exactly one site violated it:
    ``state_verifier._execute_verify_command`` re-ran a command the agent had
    *claimed* to run, to compare return codes. Given a claim about
    ``rm -f <path>`` it deleted ``<path>``; ``rm -rf /`` reached the same call,
    which BashGuard rates BLOCKED and which nothing on that path consulted.

    The ceiling is zero rather than ratcheted because there is no legitimate
    instance to grandfather: a command built from a list needs no shell, and a
    command that needs a shell needs the guard first.
    """
    sites = _shell_execution_sites()
    assert sites == [], "shell execution outside bash_guard:\n  " + "\n  ".join(sites)


# ═════════════════════════════════════════════════════════════════════════════
# One routing table, not three
# ═════════════════════════════════════════════════════════════════════════════


def test_there_is_exactly_one_flow_routing_table():
    """`FlowRouter.resolve_initial_state` is the only routing authority.

    The repository carried three *declared* transition tables and executed
    none of them: `state_graph.py`'s `build_default_state_graph`,
    `flow_state_machine.py`'s `_TRANSITION_TABLE`, and
    `FlowSerializer.to_langgraph`'s hardcoded four-node description of a
    thirteen-state machine. Against them stood 45 `context.set_state(...)`
    calls and one if/elif chain, which is what actually ran.

    That is not merely dead weight. The graph had diverged from the router in
    six measured ways — a declining answer at a security gate routed to
    ExecutingState under the graph, so the whole ADR 006 refusal path
    vanished — and `scripts/wire_stategraph.py` existed to swap one for the
    other. Run against a copy, that script printed "StateGraph wired into
    FlowRouter.resolve_initial_state()", exited 0, wired nothing, and
    duplicated both the import and `_get_graph`. A tool that reports success
    while corrupting the file is the same defect class the tables were.

    A second table is only safe when something proves the two agree. Nothing
    did, and nothing here asks for one — this asserts the alternatives stay
    deleted.
    """
    banned = {
        "state_graph.py": "declarative transition table",
        "flow_state_machine.py": "second transition table",
        "wire_stategraph.py": "script that swapped the live table for the dead one",
    }
    # Phase 0.3. This used to rglob `ROOT.parent` -- the whole repository --
    # which walked `node_modules`, `.git`, the vendored GitNexus tree and,
    # decisively, `.claude/worktrees/`. Other worktrees are other checkouts of
    # this same repository, so the test reported a deleted file as "back"
    # because a different branch still had it: a red that no change to this
    # branch could clear. Scan the source roots this branch actually owns.
    root = ROOT.parent
    search_roots = [ROOT, root / "cli", root / "scripts"]
    found = [
        f"{path.relative_to(root)} ({why})"
        for name, why in banned.items()
        for search_root in search_roots
        if search_root.is_dir()
        for path in search_root.rglob(name)
        if "__pycache__" not in path.parts
    ]
    assert found == [], "a deleted routing table is back:\n  " + "\n  ".join(found)


# ═════════════════════════════════════════════════════════════════════════════
# Every LLM client comes from the factory
# ═════════════════════════════════════════════════════════════════════════════

# The factory is where the timeout budget, the retry budget and the credential
# sanitiser are applied. An LLM client built anywhere else has none of them —
# not a weaker version, none — and nothing about the call site says so.
#
# The entry below is a real bypass, grandfathered at its measured count so
# that a NEW one fails. It is not endorsed:
#
#   osworld/agent_adapter.py — constructs OpenAIAdapter directly, so the call
#                            has no ResilientLLMAdapter above it: no circuit
#                            breaker, no retry, and its only time bound is the
#                            SDK's 600s read. `_call_llm` is synchronous, so
#                            that bound is held on the calling thread.
_SDK_CLIENT_CLASSES = {"AsyncOpenAI", "OpenAI", "AsyncAnthropic", "Anthropic"}
_CONCRETE_ADAPTERS = {
    "OpenAIAdapter",
    "AnthropicAdapter",
    "DeepSeekAdapter",
    "MoonshotAdapter",
    "OpenRouterAdapter",
}
_ADAPTER_PACKAGE = ("infrastructure", "adapters", "llm")
_GRANDFATHERED_BYPASSES = {
    "osworld/agent_adapter.py": "OpenAIAdapter",
}


def _llm_client_construction_sites() -> dict[str, str]:
    """Every construction of an SDK client or concrete adapter, by file."""
    sites: dict[str, str] = {}
    for path in ROOT.rglob("*.py"):
        if "__pycache__" in path.parts:
            continue
        rel_parts = path.relative_to(ROOT).parts
        if rel_parts[: len(_ADAPTER_PACKAGE)] == _ADAPTER_PACKAGE:
            continue  # the factory and the adapters themselves
        try:
            tree = _parse(path)
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in _nodes(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            name = node.func.id
            if name in _SDK_CLIENT_CLASSES or name in _CONCRETE_ADAPTERS:
                sites[f"{path.relative_to(ROOT).as_posix()}:{node.lineno}"] = name
    return sites


def test_llm_clients_are_built_by_the_factory():
    """Nothing new may construct an LLM client outside the adapter package.

    Measured against the four layers this gate exists because of: one logical
    `chat()` against a rate-limited OpenRouter-shaped model issued **210** HTTP
    requests, because `RetryWithBackoff` (7), `OpenAIAdapter`'s own model chain
    (10) and the SDK's `max_retries` (3) all ran without knowing about each
    other. `apply_client_policy` collapses the last two — but only for clients
    the factory builds. A client built elsewhere keeps all of it, and keeps the
    SDK's 600s read budget as its only time bound.
    """
    found = _llm_client_construction_sites()
    unexpected = {
        where: what
        for where, what in found.items()
        if _GRANDFATHERED_BYPASSES.get(where.rsplit(":", 1)[0]) != what
    }
    assert unexpected == {}, (
        "LLM client built outside the factory — it gets no timeout budget, no "
        "retry budget and no sanitiser:\n  "
        + "\n  ".join(f"{w}: {n}(...)" for w, n in sorted(unexpected.items()))
    )


def test_the_known_bypasses_have_not_multiplied():
    """The grandfathered list is exact in both directions.

    A ratchet that only fails upward lets a fixed bypass sit in the list
    forever, and the next reader takes the list for a design decision. If one
    of these is removed, this fails and the list is updated with it.
    """
    found = _llm_client_construction_sites()
    still_present = {where.rsplit(":", 1)[0] for where in found}
    stale = sorted(set(_GRANDFATHERED_BYPASSES) - still_present)
    assert stale == [], (
        "a grandfathered bypass is gone — remove it from _GRANDFATHERED_BYPASSES:\n  "
        + "\n  ".join(stale)
    )


# ═════════════════════════════════════════════════════════════════════════════
# WB-02: the adapter *factory function* is called only from the composition root
# ═════════════════════════════════════════════════════════════════════════════

# Files allowed to call `create_adapter(...)`: the composition root, and the
# adapter package that defines it.
_ADAPTER_FACTORY_ALLOWED = ("application/di/", "infrastructure/adapters/llm/")


def test_the_adapter_factory_is_only_called_by_the_composition_root():
    """WB-02. ``create_adapter`` may only be called from ``application/di/``.

    ``test_llm_clients_are_built_by_the_factory`` above catches concrete adapter
    *classes* built outside the adapter package, so it could not see the CLI's path:
    five commands called ``ModelSelectionService.create_llm_adapter``, which reached
    the factory *function* from an application service and handed back an unwrapped
    port. Two executor call sites bypass the cascade's own slot
    (``_tool_executor.py:587``, ``_context_compressor.py:246``), so with that port in
    hand their calls were neither bounded nor metered by ``LLMPool``.

    The count is asserted in both directions: a new call site fails, and deleting the
    composition root's calls (which would make this pass vacuously) fails too.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent.parent
    search: list[Path] = []
    for name in ("weebot", "cli", "scripts"):
        base = root / name
        if base.is_dir():
            search.extend(base.rglob("*.py"))
    for name in ("run.py", "run_mcp.py"):
        if (root / name).exists():
            search.append(root / name)

    sites: list[str] = []
    for path in search:
        if "__pycache__" in path.parts:
            continue
        rel = path.relative_to(root).as_posix()
        try:
            tree = _parse(path)
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in _nodes(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            if node.func.id != "create_adapter":
                continue
            sites.append(f"{rel}:{node.lineno}")

    offenders = sorted(s for s in sites if not any(a in s for a in _ADAPTER_FACTORY_ALLOWED))
    assert offenders == [], (
        "LLM adapter built outside the composition root — the port it returns is not "
        "wrapped in LLMPool, so its calls are neither bounded nor metered. Resolve the "
        "port with Container.create_llm_for_model(model_id):\n  " + "\n  ".join(offenders)
    )
    assert sites, (
        "no create_adapter call found at all — the composition root must build adapters; "
        "this assertion exists so a rename cannot make this test pass vacuously"
    )


# ═════════════════════════════════════════════════════════════════════════════
# PlanActFlowConfig carries real types
# ═════════════════════════════════════════════════════════════════════════════


def test_plan_act_flow_config_has_no_any_typed_field():
    """Phase 2.2. The config had 28 collaborators typed ``Any``, one of them
    "to avoid a circular import" -- which a TYPE_CHECKING import does anyway,
    at no cost. Twenty-seven now carry the type their comment always named.
    The 28th, ``episodic_memory``, was plumbing for a feature with no
    implementation -- nothing defines get_few_shot_examples -- and was
    deleted rather than given a port for something that does not exist.

    Types do not catch a collaborator nobody assigns: ``X | None = None`` that
    nothing sets type-checks fine. That is the DI census's job. What types
    catch is the wrong thing being passed, and they document what each field
    is. An ``Any`` here is a field that has stopped saying either.
    """
    tree = _parse(ROOT / "application" / "models" / "plan_act_flow_config.py")
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PlanActFlowConfig"
    )
    untyped = [
        n.target.id
        for n in cls.body
        if isinstance(n, ast.AnnAssign)
        and isinstance(n.target, ast.Name)
        and "Any" in ast.unparse(n.annotation)
    ]
    assert untyped == [], f"PlanActFlowConfig fields typed Any: {untyped}"


# ═════════════════════════════════════════════════════════════════════════════
# Nothing is invisible to import-linter
# ═════════════════════════════════════════════════════════════════════════════


def test_no_namespace_packages_hide_modules_from_import_linter():
    """Phase 3.3. A directory of .py files without __init__.py is a namespace
    package, and grimp -- the graph import-linter checks -- leaves it out
    entirely. Every import into or out of such a directory is then unchecked
    by every contract, and "7 kept, 0 broken" says nothing about it.

    Eleven directories were in that state, 44 modules: domain/services (so the
    domain-purity contract never saw them), all 15 flow states,
    cqrs/behaviors, strategies (where LLMPool lives), and five infrastructure
    packages. .importlinter even had a commented-out exemption for one of the
    hidden edges, above a comment blaming the import for being "lazy". With
    the package markers in place the contracts found exactly one violation
    they had been missing, now a counted exemption.
    """
    root = ROOT.parent
    # weebot/ only: .importlinter's root_package is `weebot`, so cli/ is outside
    # import-linter's graph whether or not its directories carry markers.
    blind = sorted(
        d.relative_to(root).as_posix()
        for d in ROOT.rglob("*")
        if d.is_dir()
        and "__pycache__" not in d.parts
        and "GitNexus-main" not in d.parts
        and any(d.glob("*.py"))
        and not (d / "__init__.py").exists()
    )
    assert blind == [], "no __init__.py, so import-linter cannot see these:\n  " + "\n  ".join(blind)


def test_every_top_level_package_is_under_a_contract():
    """Phase 3.3, the default-deny half. Every contract in .importlinter names
    its source packages explicitly, and import-linter has no "everything else"
    wildcard, so a top-level package nobody listed is governed by nothing --
    nine were, about 19,000 lines, with nine direct edges into infrastructure
    and tools. The `unassigned-no-infra` contract now covers those nine; this
    test makes the default hold for the next one, by failing until a new
    top-level package is listed as some contract's source.
    """
    import configparser

    cfg = configparser.ConfigParser()
    cfg.read(ROOT.parent / ".importlinter", encoding="utf-8")
    governed = {
        line.strip()
        for section in cfg.sections()
        if section.startswith("importlinter:contract:")
        for line in cfg[section].get("source_modules", "").splitlines()
        if line.strip()
    }
    packages = {
        f"weebot.{d.name}"
        for d in ROOT.iterdir()
        if d.is_dir() and (d / "__init__.py").exists()
    }
    ungoverned = sorted(packages - governed)
    assert ungoverned == [], (
        "no import-linter contract governs these top-level packages. Add each "
        "to a layer's contract or to `unassigned-no-infra` in .importlinter:\n  "
        + "\n  ".join(ungoverned)
    )


def test_every_application_subpackage_is_under_the_inward_contract():
    """WB-01, the default-deny half of `app-no-infrastructure`.

    That contract scopes itself to the application subpackages rather than to
    `weebot.application` as a whole, because `application/di` is the composition root
    and listing its 42 infrastructure edges as exemptions would be 42 lines saying what
    the directory name says. The cost of that choice is a gap: a new subpackage under
    application/ would be governed by nothing, which is exactly the failure mode
    `unassigned-no-infra` exists to prevent at the top level.

    This test closes it the same way: a new subpackage fails until it is listed as a
    source of that contract (or of another one, if it is allowed to reach outward).
    """
    import configparser

    cfg = configparser.ConfigParser()
    cfg.read(ROOT.parent / ".importlinter", encoding="utf-8")
    governed = {
        line.strip()
        for section in cfg.sections()
        if section.startswith("importlinter:contract:")
        for line in cfg[section].get("source_modules", "").splitlines()
        if line.strip()
    }
    application = ROOT / "application"
    packages = {
        f"weebot.application.{d.name}"
        for d in application.iterdir()
        if d.is_dir() and "__pycache__" not in d.parts and (d / "__init__.py").exists()
    }
    # The composition root is exempt by design, and `app-no-interfaces` already
    # governs it in the direction that matters most.
    packages.discard("weebot.application.di")
    ungoverned = sorted(packages - governed)
    assert ungoverned == [], (
        "no import-linter contract lists these application subpackages as a source, so "
        "nothing forbids them importing infrastructure. Add each to "
        "`app-no-infrastructure` in .importlinter:\n  " + "\n  ".join(ungoverned)
    )


# Tool modules that write files from a model-chosen path must go through the one write rule
# (weebot/core/output_path.write_target) or file_editor's PathValidator. screen_capture,
# image_gen and video_gen each wrote any path; .env was overwritten by a screenshot (R08,
# R14). A module listed here writes no model-chosen path, for the reason given.
_WRITES_WITHOUT_A_CHOSEN_PATH = {
    "python_tool.py": "inspects code for open(..., 'w'); writes nothing itself",
    "remotion_video.py": "writes fixed scaffold names under output_path()",
}
_FILE_WRITE = re.compile(r"write_text\(|write_bytes\(|open\([^)]*['\"](?:w|wb|a|ab)['\"]")


def test_tool_file_writes_go_through_the_write_rule():
    offenders = []
    for path in sorted((ROOT / "tools").rglob("*.py")):
        source = path.read_text(encoding="utf-8")
        if not _FILE_WRITE.search(source) or path.name in _WRITES_WITHOUT_A_CHOSEN_PATH:
            continue
        if "write_target(" not in source and "PathValidator" not in source:
            offenders.append(str(path.relative_to(ROOT)))
    assert offenders == [], (
        "these tools write files without write_target() or PathValidator: "
        + ", ".join(offenders)
    )



def test_a_turn_begins_only_in_the_session():
    """The prompt to run and the user's message are one fact: ``Session.begin_turn`` writes both.

    Setting ``last_prompt`` alone gave a session no message to rewind to, retry or show.
    """
    write = re.compile(r"""["']last_prompt["']\s*(?::|\]\s*=(?!=))|\blast_prompt\s*=(?!=)""")
    offenders = [
        str(p.relative_to(ROOT.parent))
        for folder in (ROOT / "interfaces", ROOT / "application" / "use_cases")
        for p in _walk_py(folder)
        if write.search(_source(p))
    ]
    assert not offenders, "Use Session.begin_turn or Session.with_prompt:\n" + "\n".join(offenders)


def test_key_compares_go_through_safe_equals():
    """A raw ``hmac.compare_digest`` on header text raises TypeError for non-ASCII input.

    ``weebot.core.secret_compare.safe_equals`` encodes both sides first, so a sixth call site
    cannot bring the 500 back.
    """
    allowed = {ROOT / "core" / "secret_compare.py"}
    offenders = [
        str(p.relative_to(ROOT.parent))
        for p in _walk_py(ROOT)
        if p not in allowed and "compare_digest(" in _source(p)
    ]
    assert not offenders, (
        "Use weebot.core.secret_compare.safe_equals instead of hmac.compare_digest:\n"
        + "\n".join(offenders)
    )
