"""Tests for GitHub all-repo periodic sync, PR lifecycle tracking, and repo-profiled project recommendations."""
from __future__ import annotations

import contextlib
import json
from types import SimpleNamespace

import pytest

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.tool_policy import classify_tool
from botheart.plugins.builtin import github_watch


class _NoopGuardrails:
    @contextlib.asynccontextmanager
    async def request(self, *args, **kwargs):
        yield SimpleNamespace()


class _FakeContent:
    def __init__(self, raw: bytes):
        self._raw = raw

    async def iter_chunked(self, size: int):
        for i in range(0, len(self._raw), size):
            yield self._raw[i : i + size]


class _FakeResponse:
    def __init__(self, status: int, payload=None, headers=None, text_body: str = ""):
        self.status = status
        self._payload = payload
        self.headers = headers or {}
        self._text = text_body
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else text_body.encode("utf-8")
        self.content = _FakeContent(raw)

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def json(self):
        return self._payload

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, handler):
        self._handler = handler

    def get(self, url, headers=None, params=None, **_kwargs):
        return self._handler(url, headers or {}, params or {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _make_ctx(db: DB, sent: list[tuple[str, str]]):
    async def send_text(channel, text):
        sent.append((channel.key(), text))

    return SimpleNamespace(
        db=db,
        guardrails=_NoopGuardrails(),
        send_text=send_text,
        llm=None,
    )


@pytest.mark.asyncio
async def test_token_file_and_all_repo_sync_with_interest_profile(tmp_path, monkeypatch):
    tok_file = tmp_path / "github.token"
    tok_file.write_text("github_pat_test_secret_123\n", encoding="utf-8")
    monkeypatch.setattr(settings, "github_token", "")
    monkeypatch.setattr(settings, "github_token_file", str(tok_file))
    monkeypatch.setattr(settings, "github_owner_username", "kindness314")
    monkeypatch.setattr(settings, "github_repos", "")
    monkeypatch.setattr(settings, "github_repo_sync_hours", 6)

    assert github_watch._github_token() == "github_pat_test_secret_123"
    assert classify_tool("github_watch", "github_discover", False) == "auto"

    db = DB(str(tmp_path / "botheart.db"))
    await db.init()
    await db.conn.executescript(github_watch._SCHEMA)
    await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
    await db.execute("INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)", ("p_owner", "qqbot", "owner1"))
    await db.conn.commit()
    try:
        ctx = _make_ctx(db, [])
        calls: list[str] = []

        def handler(url, headers, params):
            calls.append(url)
            assert headers.get("Authorization") == "Bearer github_pat_test_secret_123"
            if url.endswith("/users/kindness314/repos"):
                return _FakeResponse(200, [
                    {
                        "full_name": "kindness314/BotHeart",
                        "language": "Python",
                        "topics": ["ai-agent", "fastapi"],
                        "description": "Personal AI companion bot with Android Compose app",
                        "pushed_at": "2026-12-11T10:00:00Z",
                        "private": False,
                        "fork": False,
                        "archived": False,
                        "stargazers_count": 12,
                    },
                    {
                        "full_name": "kindness314/OldArchived",
                        "language": "C",
                        "archived": True,
                        "pushed_at": "2024-01-01T00:00:00Z",
                    },
                ])
            if url.endswith("/user/repos"):
                return _FakeResponse(200, [
                    {
                        "full_name": "kindness314/PrivateNotes",
                        "language": "Kotlin",
                        "topics": ["android"],
                        "description": "Private Android app",
                        "pushed_at": "2026-12-10T10:00:00Z",
                        "private": True,
                        "fork": False,
                        "archived": False,
                        "stargazers_count": 0,
                    },
                ])
            return _FakeResponse(200, [])

        synced = await github_watch._sync_owner_repos(ctx, _FakeSession(handler), force=True)
        names = [r["full_name"] for r in synced]
        assert names == ["kindness314/BotHeart", "kindness314/PrivateNotes"]
        assert "kindness314/OldArchived" not in names

        # Second call without force uses cache (no extra network calls)
        before_calls = len(calls)
        synced2 = await github_watch._sync_owner_repos(ctx, _FakeSession(handler), force=False)
        assert len(calls) == before_calls
        assert len(synced2) == 2

        profile = await github_watch._load_interest_profile(ctx)
        assert "Python" in profile["languages"]
        assert "Kotlin" in profile["languages"]
        assert "ai-agent" in profile["domains"]
        assert "android" in profile["domains"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_pr_lifecycle_tracking_notifies_new_pr_comments_and_merge(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "github_notify_channel", "qqbot:private:owner1")
    monkeypatch.setattr(settings, "github_notify_existing", False)
    monkeypatch.setattr(settings, "github_token", "")
    monkeypatch.setattr(settings, "github_token_file", "")

    db = DB(str(tmp_path / "botheart.db"))
    await db.init()
    await db.conn.executescript(github_watch._SCHEMA)
    await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
    await db.execute("INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)", ("p_owner", "qqbot", "owner1"))
    await db.conn.commit()
    try:
        sent: list[tuple[str, str]] = []
        ctx = _make_ctx(db, sent)

        # Round 1: baseline with PR #1 open (0 comments) -> silent baseline
        pr1_open = {
            "number": 1,
            "title": "feat: add radar",
            "html_url": "https://github.com/kindness314/BotHeart/pull/1",
            "user": {"login": "alice"},
            "state": "open",
            "comments": 0,
            "created_at": "2026-12-11T08:00:00Z",
            "updated_at": "2026-12-11T08:00:00Z",
            "pull_request": {"merged_at": None},
        }
        await github_watch._poll_repo(
            ctx, _FakeSession(lambda u, h, p: _FakeResponse(200, [pr1_open])), "kindness314/BotHeart"
        )
        assert sent == []

        # Round 2: PR #1 gets 2 new comments + new PR #2 opened
        pr1_commented = {**pr1_open, "comments": 2, "updated_at": "2026-12-11T09:00:00Z"}
        pr2_new = {
            "number": 2,
            "title": "fix: calendar cache",
            "html_url": "https://github.com/kindness314/BotHeart/pull/2",
            "user": {"login": "bob"},
            "state": "open",
            "comments": 0,
            "created_at": "2026-12-11T09:05:00Z",
            "updated_at": "2026-12-11T09:05:00Z",
            "pull_request": {"merged_at": None},
        }
        await github_watch._poll_repo(
            ctx, _FakeSession(lambda u, h, p: _FakeResponse(200, [pr2_new, pr1_commented])), "kindness314/BotHeart"
        )
        assert len(sent) == 2
        assert any("新 PR #2" in txt for _, txt in sent)
        assert any("PR #1 有 2 条新评论" in txt for _, txt in sent)

        # Round 3: PR #1 merged
        pr1_merged = {
            **pr1_commented,
            "state": "closed",
            "pull_request": {"merged_at": "2026-12-11T10:00:00Z"},
        }
        await github_watch._poll_repo(
            ctx, _FakeSession(lambda u, h, p: _FakeResponse(200, [pr2_new, pr1_merged])), "kindness314/BotHeart"
        )
        assert len(sent) == 3
        assert "PR #1 已合并" in sent[-1][1]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_discover_projects_filters_own_repos_and_deduplicates(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "github_owner_username", "kindness314")
    monkeypatch.setattr(settings, "github_repos", "")
    monkeypatch.setattr(settings, "github_token", "")
    monkeypatch.setattr(settings, "github_token_file", "")

    db = DB(str(tmp_path / "botheart.db"))
    await db.init()
    await db.conn.executescript(github_watch._SCHEMA)
    await db.execute("INSERT INTO persons(id, name, created_at) VALUES(?,?,1)", ("p_owner", "Owner"))
    await db.execute("INSERT INTO bindings(person_id, platform, external_id, is_owner) VALUES(?,?,?,1)", ("p_owner", "qqbot", "owner1"))
    await db.conn.commit()
    try:
        ctx = _make_ctx(db, [])
        await db.kv_set(
            "github:synced_repos",
            json.dumps([{"full_name": "kindness314/BotHeart", "language": "Python", "topics": ["ai-agent"], "description": "agent"}]),
        )
        await db.kv_set("github:synced_repos_at", "9999999999")
        await db.kv_set(
            "github:interest_profile",
            json.dumps({"languages": ["Python"], "topics": ["ai-agent"], "domains": ["ai-agent"], "repo_count": 1}),
        )

        search_results = [
            {"full_name": "kindness314/BotHeart", "description": "own", "stargazers_count": 500, "language": "Python", "html_url": "https://github.com/kindness314/BotHeart"},
            {"full_name": "coolorg/agent-kit", "description": "Lightweight Python agent toolkit", "stargazers_count": 4200, "language": "Python", "topics": ["ai-agent"], "html_url": "https://github.com/coolorg/agent-kit", "pushed_at": "2026-12-10T00:00:00Z"},
            {"full_name": "coolorg/fast-mcp", "description": "Fast MCP server framework", "stargazers_count": 3100, "language": "Python", "topics": ["mcp"], "html_url": "https://github.com/coolorg/fast-mcp", "pushed_at": "2026-12-09T00:00:00Z"},
        ]

        def fake_session_ctor(*args, **kwargs):
            return _FakeSession(lambda u, h, p: _FakeResponse(200, {"items": search_results}))

        monkeypatch.setattr(github_watch.aiohttp, "ClientSession", fake_session_ctor)

        res1 = await github_watch.discover_projects(ctx, limit=1, mark_seen=True)
        assert [p["full_name"] for p in res1["projects"]] == ["coolorg/agent-kit"]

        # Second call skips already-recommended coolorg/agent-kit and returns fast-mcp
        res2 = await github_watch.discover_projects(ctx, limit=1, mark_seen=True)
        assert [p["full_name"] for p in res2["projects"]] == ["coolorg/fast-mcp"]
    finally:
        await db.close()
