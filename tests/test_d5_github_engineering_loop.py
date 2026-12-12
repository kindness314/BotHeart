import contextlib
import json
from types import SimpleNamespace

import pytest

from botheart.config import settings
from botheart.core.db import DB
from botheart.core.outbound_history import list_recent_safe_plugin_events
from botheart.plugins.builtin import github_watch as gh
from botheart.schemas.message import ChannelType, ChatChannel, ChatMessage, Platform
from botheart.tasks import TaskStore


class _FakeGuardrails:
    @contextlib.asynccontextmanager
    async def request(self, *_args, **_kwargs):
        yield


class _FakeResp:
    def __init__(self, status: int, data, headers: dict | None = None):
        self.status = status
        self._data = data
        self.headers = headers or {}

    async def json(self):
        return self._data

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f"HTTP {self.status}")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


class _FakeSession:
    def __init__(self, routes: dict[str, list[_FakeResp]]):
        self._routes = routes

    def get(self, url, **_kwargs):
        for suffix, queue in self._routes.items():
            if url.endswith(suffix):
                return queue.pop(0)
        return _FakeResp(404, {})


def test_distill_release_notes_cleans_markdown():
    raw = """
    <!-- comment -->
    ## What's Changed
    ![banner](https://example.com/a.png)
    - Fix streaming cancellation by @dev in [#12](https://github.com/a/b/pull/12)
    * Add `RemoteInput` quick reply
    **Full Changelog**: https://github.com/a/b/compare/v1...v2
    """
    notes = gh.distill_release_notes(raw)
    assert "Fix streaming cancellation" in notes
    assert "RemoteInput" in notes
    assert "Full Changelog" not in notes
    assert "banner" not in notes


@pytest.mark.asyncio
async def test_ci_failure_alert_and_release_digest_respect_first_run_baseline(tmp_path, monkeypatch):
    db = DB(tmp_path / "gh-d5.db")
    await db.init()
    await db.conn.executescript(gh._SCHEMA)
    await db.conn.commit()
    try:
        monkeypatch.setattr(settings, "github_notify_channel", "qqbot:private:owner")
        sent: list[str] = []

        async def send_text(_chan, text):
            sent.append(text)

        ctx = SimpleNamespace(db=db, guardrails=_FakeGuardrails(), send_text=send_text)
        repo = "demo/app"

        # Round 1 (baseline): old failure and old release should NOT spam
        session1 = _FakeSession({
            "/actions/runs": [_FakeResp(200, {
                "workflow_runs": [
                    {"id": 1001, "name": "CI", "head_branch": "main", "conclusion": "failure",
                     "html_url": "https://github.com/demo/app/actions/runs/1001", "head_commit": {"message": "old fail"}}
                ]
            })],
            "/releases": [_FakeResp(200, [
                {"tag_name": "v1.0.0", "name": "Init", "draft": False, "body": "- init",
                 "html_url": "https://github.com/demo/app/releases/tag/v1.0.0", "published_at": "2026-12-01T00:00:00Z"}
            ])],
        })
        assert await gh._poll_ci_failures(ctx, session1, repo) == []
        assert await gh._poll_releases(ctx, session1, repo) == []
        assert sent == []

        # Round 2: new CI failure + new release alert immediately and sync to Companion events
        session2 = _FakeSession({
            "/actions/runs": [_FakeResp(200, {
                "workflow_runs": [
                    {"id": 1002, "name": "Unit Tests", "head_branch": "main", "conclusion": "failure",
                     "html_url": "https://github.com/demo/app/actions/runs/1002",
                     "head_commit": {"message": "feat: new parser\ndetails"}},
                    {"id": 1003, "name": "Lint", "head_branch": "main", "conclusion": "success",
                     "html_url": "https://github.com/demo/app/actions/runs/1003"},
                ]
            })],
            "/releases": [_FakeResp(200, [
                {"tag_name": "v1.1.0", "name": "Streaming", "draft": False,
                 "body": "## What's Changed\n- Support NDJSON streaming\n- Fix reconnect bug",
                 "html_url": "https://github.com/demo/app/releases/tag/v1.1.0", "published_at": "2026-12-12T00:00:00Z"}
            ])],
        })
        ci_alerts = await gh._poll_ci_failures(ctx, session2, repo)
        rel_alerts = await gh._poll_releases(ctx, session2, repo)
        assert len(ci_alerts) == 1 and ci_alerts[0]["run_id"] == 1002
        assert len(rel_alerts) == 1 and rel_alerts[0]["tag"] == "v1.1.0"
        assert any("GitHub CI 失败" in text and "Unit Tests" in text for text in sent)
        assert any("新版本发布" in text and "Support NDJSON streaming" in text for text in sent)

        # Successful send_text already writes origin='plugin' in runtime; avoid duplicate safe_plugin_events
        safe_events = await list_recent_safe_plugin_events(db, ["qqbot:private:owner"], since_ts=0, limit=5)
        assert safe_events == []

        # When send_text fails, run is NOT marked seen and ETag is NOT advanced so retry succeeds later
        async def failing_send(_chan, _text):
            raise RuntimeError("qq offline")

        ctx_fail = SimpleNamespace(db=db, guardrails=_FakeGuardrails(), send_text=failing_send)
        session3 = _FakeSession({
            "/actions/runs": [_FakeResp(200, {
                "workflow_runs": [
                    {"id": 1004, "name": "Deploy", "head_branch": "main", "conclusion": "failure",
                     "html_url": "https://github.com/demo/app/actions/runs/1004",
                     "head_commit": {"message": ""}},
                ]
            }, headers={"ETag": '"etag-fail-1004"'})],
        })
        assert await gh._poll_ci_failures(ctx_fail, session3, repo) == []
        assert await db.kv_get(f"github:ci_etag:{repo}") != '"etag-fail-1004"'

        # Retry with healthy send delivers run 1004 (and handles empty head_commit.message safely)
        session4 = _FakeSession({
            "/actions/runs": [_FakeResp(200, {
                "workflow_runs": [
                    {"id": 1004, "name": "Deploy", "head_branch": "main", "conclusion": "failure",
                     "html_url": "https://github.com/demo/app/actions/runs/1004",
                     "head_commit": {"message": ""}},
                ]
            }, headers={"ETag": '"etag-ok-1004"'})],
        })
        retry_alerts = await gh._poll_ci_failures(ctx, session4, repo)
        assert len(retry_alerts) == 1 and retry_alerts[0]["run_id"] == 1004
        assert await db.kv_get(f"github:ci_etag:{repo}") == '"etag-ok-1004"'
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_github_issue_or_pr_to_task_creates_and_deduplicates(tmp_path):
    db = DB(tmp_path / "gh-task.db")
    await db.init()
    try:
        store = TaskStore(db)
        await store.init()
        chan = ChatChannel(platform=Platform.QQBOT, channel_type=ChannelType.PRIVATE, channel_id="owner")
        msg = ChatMessage(platform=Platform.QQBOT, channel=chan, sender_id="owner", sender_name="我")

        async def is_owner(_m):
            return True

        ctx = SimpleNamespace(db=db, msg=msg, is_owner=is_owner, guardrails=_FakeGuardrails(), tasks=store)
        session = _FakeSession({
            "/issues/42": [
                _FakeResp(200, {
                    "number": 42,
                    "title": "Fix websocket reconnect timeout",
                    "html_url": "https://github.com/demo/app/pull/42",
                    "body": "Handles empty resumed payload properly.",
                    "user": {"login": "alice"},
                    "pull_request": {"url": "https://api.github.com/repos/demo/app/pulls/42"},
                }),
                _FakeResp(200, {
                    "number": 42,
                    "title": "Fix websocket reconnect timeout",
                    "html_url": "https://github.com/demo/app/pull/42",
                    "body": "Handles empty resumed payload properly.",
                    "user": {"login": "alice"},
                    "pull_request": {"url": "https://api.github.com/repos/demo/app/pulls/42"},
                }),
            ]
        })
        first = await gh._create_task_from_github(ctx, "demo/app", 42, priority="high", note="今晚合入", session=session)
        assert first["created"] is True and first["kind"] == "pr"
        assert "[demo/app#42]" in first["title"]

        second = await gh._create_task_from_github(ctx, "demo/app", 42, priority="high", session=session)
        assert second["deduplicated"] is True and second["task_id"] == first["task_id"]
    finally:
        await db.close()
