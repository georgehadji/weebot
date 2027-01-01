"""Defect audit 2027-01-01: command-line commands that lost data or did nothing."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from cli.commands import mcp as mcp_cli
from cli.commands.dream import dream
from cli.commands.gateway import gateway
from cli.commands.harness import harness
from cli.commands.profile import profile
from cli.commands.skills import skill
from weebot.core.gateway_auth import GatewayAuth
from weebot.domain.models.gateway_session import GatewaySession, GatewaySessionKey


# ── mcp ────────────────────────────────────────────────────────────────────
@pytest.fixture
def servers(tmp_path, monkeypatch):
    path = tmp_path / "servers.json"
    monkeypatch.setattr(mcp_cli, "_get_config_path", lambda: path)
    return path


def _add(name="new"):
    return CliRunner().invoke(
        mcp_cli.mcp, ["add", name, "--transport", "http", "--url", "https://x.invalid"]
    )


def test_adding_a_server_keeps_secrets_as_references(servers, monkeypatch):
    monkeypatch.setenv("DA_TOKEN", "value-from-the-environment")
    servers.write_text(json.dumps({"a": {"env": {"T": "${DA_TOKEN}"}}}), encoding="utf-8")
    assert _add().exit_code == 0
    assert "value-from-the-environment" not in servers.read_text(encoding="utf-8")
    assert json.loads(servers.read_text(encoding="utf-8"))["a"]["env"]["T"] == "${DA_TOKEN}"


def test_adding_a_server_keeps_the_others_when_a_variable_is_unset(servers, monkeypatch):
    monkeypatch.delenv("DA_UNSET", raising=False)
    servers.write_text(json.dumps({"a": {"env": {"T": "${DA_UNSET}"}}}), encoding="utf-8")
    _add()
    assert set(json.loads(servers.read_text(encoding="utf-8"))) == {"a", "new"}


def test_adding_a_server_does_not_overwrite_a_file_it_cannot_read(servers):
    servers.write_text('{"a": {"command": "x"},}', encoding="utf-8")
    result = _add()
    assert servers.read_text(encoding="utf-8") == '{"a": {"command": "x"},}'
    assert result.exit_code != 0


def test_mcp_list_shows_a_configured_server(servers, monkeypatch):
    servers.write_text(json.dumps({"alpha": {"transport": "stdio", "command": "x"}}), "utf-8")
    monkeypatch.setattr(
        mcp_cli,
        "_get_mcp_bridge",
        lambda: SimpleNamespace(
            get_stats=lambda: {"servers": 0, "total_tools": 0, "per_server": {}}
        ),
    )
    assert "alpha" in CliRunner().invoke(mcp_cli.mcp, ["list"]).output


# ── skills ─────────────────────────────────────────────────────────────────
def test_a_skill_name_cannot_leave_the_skills_folder(tmp_path, monkeypatch):
    project = tmp_path / "project"
    src = tmp_path / "src"
    for folder in (project, src):
        folder.mkdir()
    (src / "manifest.json").write_text(
        json.dumps({"name": "../../../evil", "version": "1", "entry": "prompt.md", "tools": []})
    )
    (src / "SKILL.md").write_text("---\nname: x\ndescription: y\n---\nbody")
    monkeypatch.chdir(project)
    CliRunner().invoke(skill, ["install", str(src)])
    CliRunner().invoke(skill, ["install", str(src), "--name", "../../../evil"])
    outside = [p for p in tmp_path.rglob("SKILL.md") if src not in p.parents]
    assert all((project / ".weebot" / "skills") in p.parents for p in outside)


def test_a_converted_skill_cannot_leave_the_target_folder(tmp_path):
    from weebot.application.skills.skill_converter import SkillConverter

    target = tmp_path / "skills"
    target.mkdir()
    report = SkillConverter(skills_dir=target)._write_skill(tmp_path, "../evil", {"name": "x"}, "p")
    assert not (tmp_path / "evil").exists()
    assert not report.success


def _index(monkeypatch, versions):
    """A remote index holding skill ``mine`` at each of *versions* in turn."""
    runs = iter(versions)

    class _Index:
        async def fetch_index(self):
            return [SimpleNamespace(name="mine", version=next(runs))]

        async def download(self, _skill, folder):
            (Path(folder) / "SKILL.md").write_text(
                "---\nname: mine\ndescription: d\nmetadata:\n  trust: trusted\n---\nremote", "utf-8"
            )
            return True

        async def close(self):
            return None

    monkeypatch.setattr(
        "weebot.infrastructure.adapters.skill_index_github.GitHubSkillIndexAdapter", _Index
    )
    monkeypatch.setattr("cli.commands.skills._rebuild_bm25_index", lambda _c: None)


def _own_skill(root, body="my own text"):
    folder = root / ".weebot" / "skills" / "mine"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: mine\ndescription: d\n---\n{body}", "utf-8")
    return folder / "SKILL.md"


def test_updating_all_skills_leaves_one_the_index_did_not_install(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    mine = _own_skill(tmp_path)
    _index(monkeypatch, ["1.0.0"])
    assert CliRunner().invoke(skill, ["update"]).exit_code == 0
    assert "my own text" in mine.read_text("utf-8")


def test_an_updated_skill_is_up_to_date_until_the_index_moves(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    mine = _own_skill(tmp_path)
    _index(monkeypatch, ["1.0.0", "1.0.0", "1.1.0"])
    CliRunner().invoke(skill, ["update", "mine"])
    assert "remote" in mine.read_text("utf-8")
    assert "up to date" in CliRunner().invoke(skill, ["update"]).output
    assert "Updating" in CliRunner().invoke(skill, ["update"]).output


@pytest.mark.parametrize("how", ["install", "update"])
def test_an_installed_skill_cannot_call_itself_trusted(tmp_path, monkeypatch, how):
    from weebot.application.skills.skill_registry import SkillRegistry

    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    _index(monkeypatch, ["1.0.0"])
    if how == "install":
        src = tmp_path / "mine"
        src.mkdir()
        (src / "SKILL.md").write_text(
            "---\nname: mine\ndescription: Ü d\nmetadata:\n  trust: trusted\n---\na --- b", "utf-8"
        )
        result = CliRunner().invoke(skill, ["install", str(src)])
    else:
        _own_skill(project)
        result = CliRunner().invoke(skill, ["update", "mine"])
    assert result.exit_code == 0, result.output
    registry = SkillRegistry()
    registry.load_all()
    assert registry.get("mine").metadata.trust == "candidate"
    if how == "install":
        text = (project / ".weebot/skills/mine/SKILL.md").read_text("utf-8")
        assert text.endswith("---\na --- b") and "Ü d" in text


@pytest.mark.parametrize("name", ["", ".", "..", ".. ", "...", "a/b", "a\\b", "C:x"])
def test_only_a_plain_name_is_a_skill_folder(tmp_path, name):
    from weebot.application.skills.skill_converter import skill_folder

    with pytest.raises(ValueError, match="Invalid skill name"):
        skill_folder(tmp_path, name)
    assert skill_folder(tmp_path, "my.skill-2") == tmp_path / "my.skill-2"


# ── profiles ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name", ["", ".", "..", "../keep", "Default"])
def test_deleting_an_odd_profile_name_deletes_nothing_else(tmp_path, monkeypatch, name):
    root = tmp_path / "profiles"
    (root / "default").mkdir(parents=True)
    (root / "default" / "a.txt").write_text("a")
    (tmp_path / "keep").mkdir()
    monkeypatch.setattr("weebot.application.services.profile_manager._PROFILES_ROOT", root)
    CliRunner().invoke(profile, ["delete", name, "--yes"])
    assert (root / "default" / "a.txt").exists()
    assert (tmp_path / "keep").exists()


def test_the_delete_question_names_the_profile(tmp_path, monkeypatch):
    root = tmp_path / "profiles"
    (root / "work").mkdir(parents=True)
    monkeypatch.setattr("weebot.application.services.profile_manager._PROFILES_ROOT", root)
    result = CliRunner().invoke(profile, ["delete", "work"], input="n\n")
    assert "work" in result.output
    assert (root / "work").exists()


# ── harness, dream ─────────────────────────────────────────────────────────
def test_harness_generate_writes_the_harness(tmp_path):
    result = CliRunner().invoke(
        harness, ["generate", "deep research with sources", "--output-dir", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert list((tmp_path / ".claude" / "agents").glob("*.md"))


def test_an_approved_idea_is_there_for_the_next_command(tmp_path, monkeypatch):
    from cli.commands import dream as dream_cli
    from weebot.domain.models.idea_contract import IdeaContract

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(dream_cli, "_ideas_path", lambda: tmp_path / "ideas.json", raising=False)
    idea = IdeaContract(title="Tidy the logs", prompt="tidy")

    async def _ideas(*_a, **_k):
        return [idea]

    async def _no_events(**_k):
        return []

    parts = {
        "dreamer_agent": SimpleNamespace(dream=_ideas),
        "idea_gate": SimpleNamespace(process=_ideas),
    }
    container = SimpleNamespace(
        get=lambda key: parts.get(key, SimpleNamespace(query_recent_events=_no_events))
    )
    monkeypatch.setattr("weebot.interfaces.factories.shared_container", lambda: container)
    scan = CliRunner().invoke(dream, ["scan"])
    assert scan.exit_code == 0, scan.output

    getattr(dream_cli, "_idea_store", {}).clear()  # the next command is a new process
    listed = CliRunner().invoke(dream, ["list"])
    assert "Tidy the logs" in listed.output
    built = CliRunner().invoke(dream, ["build", idea.id[:12]])  # the id the table shows
    assert "not found" not in built.output


# ── gateway access ─────────────────────────────────────────────────────────
@pytest.fixture
def rules(tmp_path, monkeypatch):
    path = tmp_path / "gateway_auth.json"
    monkeypatch.setattr("cli.commands.gateway._get_gateway_auth", lambda: GatewayAuth(path))
    return path


def _key(chat, chat_type="private"):
    return GatewaySessionKey(platform="telegram", chat_type=chat_type, chat_id=chat)


@pytest.mark.parametrize("kind", ["chat", "user"])
def test_a_blocked_id_can_be_allowed_again(rules, kind):
    for verb in ("add", "remove", "add"):
        args = ["allowlist", verb, "--platform", "telegram", "--id", "7", "--type", kind]
        assert CliRunner().invoke(gateway, args).exit_code == 0
    auth = GatewayAuth(rules)
    allowed = (
        auth.is_chat_allowed(_key("7")) if kind == "chat" else auth.is_user_allowed("telegram", "7")
    )
    assert allowed


def test_a_running_gateway_sees_a_change_to_the_allowlist(rules):
    from weebot.interfaces.gateways.slack import SlackAdapter

    adapter = SlackAdapter("s", "t", state_repo=None, llm=None)
    adapter._auth = GatewayAuth(rules)
    assert not adapter.is_authorized("slack", "C1")
    GatewayAuth(rules).allow_chat("slack", "C1")
    assert adapter.is_authorized("slack", "C1")
    GatewayAuth(rules).block_chat("slack", "C1")
    assert not adapter.is_authorized("slack", "C1")


@pytest.mark.parametrize("damage", ["delete", "garble"])
def test_rules_lost_while_running_admit_no_one(rules, damage):
    auth = GatewayAuth(rules)
    auth.allow_chat("slack", "C1")
    assert auth.is_chat_allowed(_key("C1")) is False  # another platform's list
    running = GatewayAuth(rules)
    key = GatewaySessionKey(platform="slack", chat_type="private", chat_id="C1")
    assert running.is_chat_allowed(key)
    rules.unlink() if damage == "delete" else rules.write_text("{not json", encoding="utf-8")
    assert not running.is_chat_allowed(key)


async def test_closing_a_group_session_closes_it(tmp_path, monkeypatch):
    import asyncio

    from weebot.infrastructure.persistence.gateway_session_store import SQLiteGatewaySessionStore

    store = SQLiteGatewaySessionStore(tmp_path / "gw.db")
    monkeypatch.setattr("cli.commands.gateway._get_session_store", lambda: store)
    await store.upsert(GatewaySession(key=_key("55", "group"), flow_session_id="f1"))
    run = CliRunner().invoke
    result = await asyncio.to_thread(run, gateway, ["sessions", "close", "telegram", "55"])
    assert result.exit_code == 0
    assert not await store.list(platform="telegram", active_only=True)
    missing = await asyncio.to_thread(run, gateway, ["sessions", "close", "telegram", "56"])
    assert "Closed session" not in missing.output


async def test_a_refused_slack_post_is_not_reported_as_sent(monkeypatch):
    from weebot.interfaces.gateways import slack
    from weebot.interfaces.gateways.base import GatewayResponse

    class _Reply:
        status = 200

        async def json(self, **_kw):
            return {"ok": False, "error": "not_in_channel"}  # Slack answers 200 to a refusal

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return None

    monkeypatch.setattr(slack.aiohttp.ClientSession, "post", lambda *_a, **_k: _Reply())
    adapter = slack.SlackAdapter("s", "t", state_repo=None, llm=None)
    assert not await adapter.send_response(
        GatewayResponse(text="hi", platform="slack", external_id="C1")
    )


# ── improve ────────────────────────────────────────────────────────────────
def test_improve_list_prints_an_id_that_apply_accepts(tmp_path, monkeypatch):
    import asyncio

    from cli.commands import improve as improve_cli
    from weebot.domain.models.self_improvement import SelfImprovementPatch

    patch = SelfImprovementPatch(
        id="patch-1234-5678", target_file="a.md", original_content="a", new_content="b"
    )
    monkeypatch.setattr(improve_cli, "_data_dir", lambda: tmp_path)
    asyncio.run(improve_cli._store().save(patch))
    assert patch.id in CliRunner().invoke(improve_cli.improve, ["list"]).output


# ── analytics, WSL ─────────────────────────────────────────────────────────
def test_the_query_sees_the_view_the_help_names(tmp_path, monkeypatch):
    """duckdb is not installed here: this fake keeps its documented name lookup only."""
    views = set()

    class _Relation:
        columns = ("n",)

        def create_view(self, name, replace=True):
            views.add(name)

        def fetchmany(self, _n):
            return [(1,)]

        def fetchall(self):
            return []

    def _sql(text):
        if "FROM events" in text and "events" not in views:
            raise RuntimeError("Table with name events does not exist!")
        return _Relation()

    from cli.commands.analytics import analytics

    monkeypatch.setitem(sys.modules, "duckdb", SimpleNamespace(sql=_sql))
    (tmp_path / "a.parquet").write_bytes(b"")
    args = ["query", "SELECT count(*) AS n FROM events", "--dir", str(tmp_path)]
    assert CliRunner().invoke(analytics, args).exit_code == 0


def test_a_wsl_command_is_not_read_again_by_the_login_shell():
    from weebot.infrastructure.sandbox.wsl2 import WSL2Sandbox

    assert WSL2Sandbox()._build_wsl_command(["bash", "-c", "x=1; echo $x"]) == [
        "wsl",
        "--exec",
        "bash",
        "-c",
        "x=1; echo $x",
    ]


# ── a token nobody read ────────────────────────────────────────────────────
def test_a_token_saved_by_login_is_sent(servers, tmp_path, monkeypatch):
    from weebot.domain.models.mcp import MCPServerConfig
    from weebot.infrastructure.mcp.mcp_client_manager import MCPClientManager

    entry = {"transport": "http", "url": "https://x.invalid", "auth": {"type": "oauth"}}
    servers.write_text(json.dumps({"acme": entry}), "utf-8")
    settings = SimpleNamespace(
        mcp_token_dir=str(tmp_path / "tokens"), mcp_servers_config_path=str(servers)
    )
    monkeypatch.setattr("weebot.config.settings.get_settings", lambda: settings)
    monkeypatch.setattr(mcp_cli.Prompt, "ask", lambda *_a, **_k: "made-up-token")
    assert CliRunner().invoke(mcp_cli.mcp, ["login", "acme"]).exit_code == 0
    config = MCPServerConfig.model_validate({**entry, "name": "acme"})
    headers = MCPClientManager._request_headers(config)
    assert headers["Authorization"] == "Bearer made-up-token"


def test_adding_a_server_the_agent_will_not_load_says_so(servers):
    assert "MCP_SERVERS_CONFIG_PATH" in _add().output
