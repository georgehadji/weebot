"""Firecrawl is wired in as an untrusted, pinned stdio MCP server, and crawl/scrape steps are sent its tools."""

from __future__ import annotations

import json
from pathlib import Path

from weebot.application.services.tool_scope import select_tools
from weebot.core.mcp_naming import build_namespaced_name

CONFIG = Path(__file__).resolve().parents[2] / "config" / "mcp_servers.json"
TOOL = build_namespaced_name("firecrawl", "firecrawl_scrape")


def _entry() -> dict:
    return json.loads(CONFIG.read_text(encoding="utf-8"))["firecrawl"]


def test_the_server_runs_the_pinned_firecrawl_mcp_package_over_stdio():
    entry = _entry()

    assert (entry["transport"], entry["command"]) == ("stdio", "npx")
    assert entry["args"][0] == "-y"
    name, _, version = entry["args"][1].rpartition("@")
    assert (name, version.count(".")) == ("firecrawl-mcp", 2)


def test_the_key_comes_from_the_environment_not_the_file():
    assert _entry()["env"] == {"FIRECRAWL_API_KEY": "${FIRECRAWL_API_KEY}"}


def test_the_server_is_not_marked_trusted_so_every_call_asks():
    assert _entry().get("trust", "untrusted") == "untrusted"


def test_the_tools_carry_the_namespaced_name_the_scope_looks_for():
    assert TOOL == "mcp__firecrawl__firecrawl_scrape"


def test_a_scrape_step_is_sent_the_firecrawl_tools_and_a_weather_step_is_not():
    available = {TOOL, "web_search"}

    assert TOOL in select_tools("Scrape the pricing page and save it as Markdown", available)
    assert TOOL not in select_tools("What is the weather in Athens", available)
