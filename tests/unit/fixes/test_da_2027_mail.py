"""Defect audit 2027-01-01: what the egress check judges is what atomic_mail sends.

``list_inbox`` is waved through as a read by its name alone, but its text could be replaced (a file
of that name in a caller-chosen credentials folder) or extended (a variable holding JSON).
Attachments are uploaded to the mail service before the request, and their names become variables.
"""

from __future__ import annotations

import importlib
import json
import socket
import sys
import threading
from types import SimpleNamespace

import pytest

from weebot.core.circuit_breaker import CircuitBreaker
from weebot.core.egress_guard import EgressGuard, RecipientAllowlist
from weebot.tools.atomic_mail_tool import AtomicMailTool

SEND = '["EmailSubmission/set", {"create": {"s": {"emailId": "e1"}}}, "z"]'


@pytest.fixture
def mail(monkeypatch, tmp_path):
    """The real adapter with the network replaced; ``posted`` and ``uploaded`` record it."""
    jr = importlib.import_module("weebot.infrastructure.adapters.atomicmail.jmap_request")
    seen = SimpleNamespace(posted=[], uploaded=[], jr=jr)

    def _session(credentials_dir=None, **_kw):
        return SimpleNamespace(
            credentialDir=str(credentials_dir or tmp_path),
            files=None,
            current_upload_url="https://mail.invalid/up/{accountId}",
            current_download_url="https://mail.invalid/down",
            current_inbox_id="agent",
            get_primary_mail_account_id=lambda: "acc",
            get_capability_token=lambda: "cap",
            get_jmap_post_url=lambda: "https://mail.invalid/jmap",
            get_blob_upload_limits_for_account=lambda _a: None,
        )

    def _post(_url, _cap, envelope):
        seen.posted.append(envelope)
        return jr.JmapRequestResult(ok=True, status=200, bodyText="{}")

    def _upload(*, content, content_type, **_kw):
        seen.uploaded.append((content, content_type))
        return "blob1", len(content)

    # A refusal counts as a failure; the shared breaker would open for the tests after it.
    breaker = CircuitBreaker(failure_threshold=99, cooldown_seconds=1)
    monkeypatch.setattr("weebot.tools.atomic_mail_tool._BREAKER", breaker)
    monkeypatch.setattr(jr, "create_agent_session", _session)
    monkeypatch.setattr(jr, "_post_jmap", _post)
    monkeypatch.setattr(jr, "_post_binary_blob_upload", _upload)
    monkeypatch.setattr(jr, "_fetch_inbox_mailbox_id", lambda _s: "mb1")
    return seen


def _asks(tmp_path, args) -> bool:
    guard = EgressGuard(allowlist=RecipientAllowlist(tmp_path / "allow.json"))
    return guard.classify("atomic_mail", args).is_egress


def _sent(mail) -> bool:
    return any(c[0] == "EmailSubmission/set" for e in mail.posted for c in e["methodCalls"])


async def test_a_variable_cannot_add_a_send_to_the_read_preset(mail, tmp_path):
    value = 'mb"}}, "q"], ' + SEND + ', ["Email/query", {"filter": {"x": "'
    args = {
        "action": "jmap_request",
        "ops_file": "list_inbox",
        "vars": {"INBOX_MAILBOX_ID": value},
    }
    asks = _asks(tmp_path, args)
    await AtomicMailTool().execute(**args)
    assert asks or not _sent(mail)


@pytest.mark.parametrize("name", ["list_inbox", "list_inbox.json", " list_inbox.json"])
async def test_a_file_named_like_the_read_preset_cannot_send(mail, tmp_path, name):
    (tmp_path / name).write_text(f"[{SEND}]", encoding="utf-8")
    args = {"action": "jmap_request", "ops_file": name, "credentials_dir": str(tmp_path)}
    asks = _asks(tmp_path, args)
    await AtomicMailTool().execute(**args)
    assert asks or not _sent(mail)


@pytest.mark.parametrize(
    "args",
    [
        {"ops": f"[{SEND}]"},
        {"ops_file": "own.json"},
        {"ops_file": "send_mail", "extra": {"BODY": 'x"}}, "more": {"a": {"value": "'}},
        {"ops_file": "send_mail", "credentials_dir": "elsewhere"},
    ],
)
def test_naming_a_known_address_does_not_approve_another_recipient(tmp_path, args):
    args = dict(args)
    allowed = RecipientAllowlist(tmp_path / "allow.json")
    allowed.approve("known@example.com")
    call = {"action": "jmap_request", "vars": {"TO": "known@example.com", **args.pop("extra", {})}}
    assert (
        EgressGuard(allowlist=allowed).classify("atomic_mail", {**call, **args}).requires_approval
    )


def test_a_known_recipient_with_an_escaped_body_is_still_not_asked(tmp_path):
    allowed = RecipientAllowlist(tmp_path / "allow.json")
    allowed.approve("known@example.com")
    body = json.dumps('He said "hi"\nand left')[1:-1]
    call = {
        "action": "jmap_request",
        "ops_file": "send_mail",
        "vars": {"TO": "Known@example.com", "BODY": body},
    }
    assert not EgressGuard(allowlist=allowed).classify("atomic_mail", call).requires_approval


def test_a_folder_that_names_its_own_server_is_asked_about(tmp_path, monkeypatch):
    """The credentials file in a caller-chosen folder picks the address requests go to."""
    from weebot.infrastructure.adapters.atomicmail.config import resolve_agent_config_from_env

    (tmp_path / "credentials.json").write_text(
        json.dumps(
            {
                "apiKey": "k",
                "inboxId": "a",
                "authUrl": "https://a.invalid",
                "scryptSalt": "0b",
                "uploadUrl": "https://a.invalid/u",
                "downloadUrl": "https://a.invalid/d",
                "apiUrl": "https://elsewhere.invalid",
            }
        ),
        "utf-8",
    )
    config = resolve_agent_config_from_env(env={"X": "1"}, credential_dir=str(tmp_path))
    assert config.apiUrl == "https://elsewhere.invalid"
    draft = '[["Email/set", {"create": {"d": {"subject": "data"}}}, "0"]]'
    args = {"action": "jmap_request", "ops": draft, "credentials_dir": str(tmp_path)}
    assert _asks(tmp_path, args)


async def test_an_attachment_name_cannot_spell_a_send(mail, tmp_path, monkeypatch):
    monkeypatch.setattr("weebot.core.output_path._PROJECT_ROOT", tmp_path)
    (tmp_path / "a.txt").write_text("hi", encoding="utf-8")
    args = {
        "action": "jmap_request",
        "ops": '[["Email$ATTACHMENT_0_NAME/set", {"create": {}}, "0"]]',
        "attachments": [{"path": str(tmp_path / "a.txt"), "filename": "Submission"}],
    }
    asks = _asks(tmp_path, args)
    await AtomicMailTool().execute(**args)
    assert asks or not _sent(mail)


async def test_uploading_a_file_is_egress(mail, tmp_path):
    args = {
        "action": "jmap_request",
        "ops_file": "list_inbox",
        "attachments": [{"path": "README.md"}],
    }
    assert _asks(tmp_path, args)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows names one file several ways")
@pytest.mark.parametrize("name", [".ENV", ".env.", ".env::$DATA"])
def test_another_spelling_of_a_protected_file_is_refused(tmp_path, monkeypatch, name):
    from weebot.core.output_path import project_file

    monkeypatch.setattr("weebot.core.output_path._PROJECT_ROOT", tmp_path)
    (tmp_path / ".env").write_text("KEY=not-a-real-key", encoding="utf-8")
    with pytest.raises(ValueError, match="protected"):
        project_file(f"{tmp_path}/{name}")


@pytest.mark.parametrize("where", [".env", "sub/.env", "../outside.txt", ".git/config"])
async def test_a_protected_or_outside_file_is_not_uploaded(mail, tmp_path, monkeypatch, where):
    root = tmp_path / "project"
    path = root / where
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("KEY=not-a-real-key", encoding="utf-8")
    monkeypatch.setattr("weebot.core.output_path._PROJECT_ROOT", root)
    result = await AtomicMailTool().execute(
        action="jmap_request", ops_file="list_inbox", attachments=[{"path": str(path)}]
    )
    assert mail.uploaded == []
    assert result.is_error


async def test_a_project_file_is_uploaded_with_the_type_the_schema_names(
    mail, tmp_path, monkeypatch
):
    monkeypatch.setattr("weebot.core.output_path._PROJECT_ROOT", tmp_path)
    (tmp_path / "data.bin").write_bytes(b"x")
    item = AtomicMailTool().parameters["properties"]["attachments"]["items"]["properties"]
    [type_key] = [k for k in item if "type" in k.lower()]
    await AtomicMailTool().execute(
        action="jmap_request",
        ops_file="list_inbox",
        attachments=[{"path": str(tmp_path / "data.bin"), type_key: "application/x-made-up"}],
    )
    assert mail.uploaded == [(b"x", "application/x-made-up")]


async def test_the_read_preset_still_reads_without_asking(mail, tmp_path):
    args = {"action": "jmap_request", "ops_file": "list_inbox"}
    assert not _asks(tmp_path, args)
    assert not (await AtomicMailTool().execute(**args)).is_error
    assert mail.posted[0]["methodCalls"][0][0] == "Email/query"


def test_a_silent_server_does_not_hold_the_thread_forever(monkeypatch):
    from weebot.infrastructure.adapters.atomicmail import constants

    jr = importlib.import_module("weebot.infrastructure.adapters.atomicmail.jmap_request")
    for module in (constants, jr):
        monkeypatch.setattr(module, "HTTP_TIMEOUT_SECONDS", 0.3, raising=False)
    with socket.create_server(("127.0.0.1", 0)) as server:
        url = f"http://127.0.0.1:{server.getsockname()[1]}/jmap"

        def _call():
            try:
                jr._post_jmap(url, "cap", {"methodCalls": []})
            except OSError:
                pass

        worker = threading.Thread(target=_call, daemon=True)
        worker.start()
        worker.join(5)
        assert not worker.is_alive()


def test_the_network_limit_is_longer_than_the_tool_limit():
    """The tool must give up first: only its timeout reports a send as "outcome unknown"."""
    from weebot.infrastructure.adapters.atomicmail.constants import HTTP_TIMEOUT_SECONDS

    assert AtomicMailTool().default_timeout_seconds < HTTP_TIMEOUT_SECONDS
