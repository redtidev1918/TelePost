"""Mini App HTTP API tests: session endpoint, my-submissions privacy, RBAC.

Uses the real aiohttp test client with stubbed services/repositories, so the
endpoint contract (auth → principal → service) is covered without a database.
"""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from utils import api_server

pytestmark = pytest.mark.security

_SUBMITTER = {"id": 1, "telegram_user_id": 5073758941, "name": "user1",
              "created_at": 1.0}
_REVIEWER = {"id": 2, "telegram_user_id": 200, "name": "reviewer",
             "created_at": 1.0}


def _make_app(monkeypatch, authenticate_return=None, *, reviewer=False):
    """App with API routes; Mini App sessions work without API tokens."""
    monkeypatch.setattr(
        api_server, "authenticate",
        AsyncMock(return_value=authenticate_return),
    )
    publish_mock = AsyncMock(return_value={
        "status": "published", "message_id": 123,
        "link": "https://t.me/c/1/123", "media_count": 1, "document_count": 0,
    })
    monkeypatch.setattr("handlers.publish.publish_from_files", publish_mock)
    monkeypatch.setattr(api_server, "_rate_cache",
                        api_server.TTLCache(default_ttl=3600, max_size=4096))

    # Reviewer-identity source of truth (ADMIN_IDS/OWNER_ID from settings).
    monkeypatch.setenv("OWNER_ID", "100" if reviewer else "99999")
    monkeypatch.setenv("ADMIN_IDS", "100,200" if reviewer else "99999")
    from telepost.miniapp import rbac as _rbac
    monkeypatch.setattr(_rbac, "OWNER_ID", 100 if reviewer else 99999)
    monkeypatch.setattr(_rbac, "ADMIN_IDS", [100, 200] if reviewer else [99999])

    application = MagicMock()
    application.bot = AsyncMock()
    application.bot.send_message.return_value = MagicMock(message_id=321)
    app = web.Application()
    api_server.add_api_routes(app, application)
    return app, publish_mock


async def _client(app) -> TestClient:
    client = TestClient(TestServer(app))
    await client.start_server()
    return client


def _session_token(uid: int, roles, *, secret="s" * 40):
    from telepost.miniapp.session import issue_session
    os.environ["MINIAPP_SESSION_SECRET"] = secret
    return issue_session(uid, roles, username=f"user{uid}")


@pytest.mark.asyncio
async def test_direct_history_uses_verified_ownership_and_paginates(monkeypatch, tmp_path):
    from database import db_manager
    from telepost.application.posts import PublishedPostInput, record_published_post
    from telepost.storage.sqlite.submitter_notifications import SubmitterNotificationRepository

    monkeypatch.setattr(db_manager, "DB_PATH", str(tmp_path / "direct-history.db"))
    await db_manager.init_db()

    async def archive(mid, owner=None):
        return await record_published_post(PublishedPostInput(
            user_id=7, username="example", main_message_id=mid, title=f"Example {mid}",
            direct_submitter_user_id=owner,
        ))

    await archive(101)
    # The channel listener may have created the archive before the publish handler.
    await archive(101, 7)
    await archive(101, 8)
    await archive(102)
    await archive(103)
    await archive(104, 8)
    await archive(105)
    notifications = SubmitterNotificationRepository()
    await notifications.enqueue(102, 7, {
        "publication_id": 102, "source": "chat_direct", "submitter_user_id": 7,
    })
    await notifications.enqueue(103, 7, {
        "publication_id": 103, "source": "api_direct", "submitter_user_id": 7,
    })
    await notifications.enqueue_manager("publication:105", 99, {
        "publication_id": 105, "source": "chat_direct", "submitter_user_id": 7,
        "actor_kind": "user",
    })
    app, _ = _make_app(monkeypatch)
    client = await _client(app)
    route = "/api/v1/me/direct-publications"
    headers = {"Authorization": f"Bearer {_session_token(7, ['user'])}"}
    try:
        assert (await client.get(route)).status == 401
        with patch.object(api_server, "authenticate", AsyncMock(return_value={
            "id": 1, "telegram_user_id": 7, "name": "example service",
        })):
            assert (await client.get(route, headers={"Authorization": "Bearer tp_example"})).status == 403
        response = await client.get(route, params={"limit": 1}, headers=headers)
        assert response.status == 200
        page = (await response.json())["data"]
        assert [item["message_id"] for item in page["items"]] == [105]
        response = await client.get(route, params={"cursor": page["next_cursor"]}, headers=headers)
        assert response.status == 200
        page = (await response.json())["data"]
        assert [item["message_id"] for item in page["items"]] == [102, 101]
        assert "submitter_user_id" not in page["items"][0]
        assert page["next_cursor"] is None
        other = {"Authorization": f"Bearer {_session_token(8, ['user'])}"}
        response = await client.get(route, headers=other)
        assert [item["message_id"] for item in (await response.json())["data"]["items"]] == [104]
    finally:
        await client.close()


class TestMiniAppSession:
    @pytest.fixture(autouse=True)
    def _auth_token(self, monkeypatch):
        # auth.BOT_TOKEN is captured at import from config.settings (conftest
        # fake). Point it at the token the fixtures sign with.
        from telepost.miniapp import auth as miniapp_auth
        monkeypatch.setattr(
            miniapp_auth,
            "BOT_TOKEN",
            "123456:TESTTOKENabcdefghijklmnopqrstuvwxyz012345",
        )
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("language", ["zh", "en"])
    async def test_valid_session_endpoint(self, monkeypatch, language):
        monkeypatch.setattr(api_server.bot_settings, "BOT_LANGUAGE", language)
        from init_data_py.signing import sign
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        client = await _client(app)
        try:
            raw = sign({"user": '{"id":5073758941,"first_name":"A","username":"user1"}'},
                       "123456:TESTTOKENabcdefghijklmnopqrstuvwxyz012345")
            resp = await client.post("/api/v1/miniapp/session",
                                     json={"initData": raw})
            assert resp.status == 200
            data = (await resp.json())["data"]
            assert data["bot_language"] == language
            assert data["token"].startswith("ma_v1.")
            assert data["user"]["telegram_user_id"] == 5073758941
            assert "submitter" in data["user"]["roles"]
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_tampered_init_data_rejected(self, monkeypatch):
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        client = await _client(app)
        try:
            import time as _t
            resp = await client.post(
                "/api/v1/miniapp/session",
                json={"initData":
                      f"user=%7B%22id%22%3A5073758941%2C%22first_name%22%3A%22A%22%7D"
                      f"&auth_date={int(_t.time())}&hash={'0'*64}"}
            )
            assert resp.status == 401
            body = await resp.json()
            assert body["error"]["code"] == "invalid_init_data_signature"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_missing_init_data_rejected(self, monkeypatch):
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        client = await _client(app)
        try:
            resp = await client.post("/api/v1/miniapp/session", json={})
            assert resp.status == 401
            assert (await resp.json())["error"]["code"] == "missing_init_data"
        finally:
            await client.close()


class TestMiniAppPrincipal:
    @pytest.mark.asyncio
    async def test_me_with_session(self, monkeypatch):
        from telepost.miniapp.session import issue_session
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = issue_session(5073758941, ["submitter"], username="user1")
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/me",
                                    headers={"Authorization": f"Bearer {token}"})
            assert resp.status == 200
            data = (await resp.json())["data"]
            assert data["telegram_user_id"] == 5073758941
            assert data["surface"] == "mini_app"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_me_with_expired_session(self, monkeypatch):
        from telepost.miniapp.session import issue_session, verify_session
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        # Mint an already-expired token deterministically (negative TTL).
        token = issue_session(5073758941, ["submitter"], ttl=-3600)
        assert verify_session(token) is None  # sanity: expired immediately
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/me",
                                    headers={"Authorization": f"Bearer {token}"})
            assert resp.status == 401
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_api_token_still_works(self, monkeypatch):
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/me",
                                    headers={"Authorization": "Bearer tp_ok"})
            assert resp.status == 200
            assert (await resp.json())["data"]["surface"] == "api"
        finally:
            await client.close()


class TestMySubmissions:
    @pytest.mark.asyncio
    async def test_returns_logical_chain_head(self, monkeypatch):
        """One item per review chain; the superseded generations collapse."""
        from telepost.storage.sqlite import reviews as reviews_mod

        rows = [
            {"id": 13, "status": "pending", "title": "T", "tags": "#a #b",
             "media_json": "[]", "documents_json": "[]", "spoiler": 0,
             "created_at": 300.0, "source": "api", "user_id": 5073758941,
             "username": "user1", "note": "", "link": "",
             "anonymous": 0, "review_chat_id": "1", "review_message_ids": "[]",
             "updated_at": 300.0, "decided_at": None, "decided_by": None,
             "published_message_id": None, "target_id": "",
             "source_label": "", "source_ref": "", "scheduled_at": "",
             "error": "", "idempotency_key": "k", "pixiv_id": "",
             "work_type": "", "delivery_target": "",
             "review_chain_id": "chain-11", "generation": 2,
             "supersedes_review_id": 12, "refetch_request_id": "u-1",
             "submitter_user_id": 5073758941, "submitter_username": "user1",
             "generation_count": 3, "chain_created_at": 100.0},
        ]
        repo_mock = MagicMock()
        repo_mock.list_logical_submissions = AsyncMock(return_value=rows)
        monkeypatch.setattr(reviews_mod.ReviewRepository,
                            "list_logical_submissions",
                            repo_mock.list_logical_submissions)
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(5073758941, ["submitter"])
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/me/submissions",
                                    headers={"Authorization": f"Bearer {token}"})
            assert resp.status == 200
            item = (await resp.json())["data"]["items"][0]
            assert item["submission_id"] == "chain-11"
            assert item["current_review_id"] == 13
            assert item["status"] == "in_review"      # user-facing status
            assert item["refetch_count"] == 2         # A -> B -> C = 1 submission
            assert item["created_at"] == 100.0        # chain start, not generation
            assert item["tags"] == ["#a", "#b"]
            # No internal lineage/audit fields leak to the client.
            for leaked in ("refetch_request_id", "submitter_user_id",
                           "review_message_ids", "source_ref", "actor_kind"):
                assert leaked not in item
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_service_rows_never_returned(self, monkeypatch):
        """The endpoint queries the VERIFIED submitter, not the request actor."""
        from telepost.storage.sqlite import reviews as reviews_mod
        repo_mock = MagicMock()
        repo_mock.list_logical_submissions = AsyncMock(return_value=[])
        monkeypatch.setattr(reviews_mod.ReviewRepository,
                            "list_logical_submissions",
                            repo_mock.list_logical_submissions)
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(5073758941, ["submitter"])
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/me/submissions",
                                    headers={"Authorization": f"Bearer {token}"})
            assert resp.status == 200
            assert (await resp.json())["data"]["items"] == []
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_requires_auth(self, monkeypatch):
        app, _ = _make_app(monkeypatch, None)
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/me/submissions")
            assert resp.status == 401
        finally:
            await client.close()


class TestDeleteMySubmission:
    @pytest.mark.asyncio
    async def test_requires_auth(self, monkeypatch):
        app, _ = _make_app(monkeypatch, None)
        client = await _client(app)
        try:
            resp = await client.delete("/api/v1/me/submissions/13")
            assert resp.status == 401
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_hides_terminal_owned_chain(self, monkeypatch):
        from telepost.storage.sqlite import reviews as reviews_mod
        repo = MagicMock()
        repo.hide_from_own_history = AsyncMock(return_value=True)
        monkeypatch.setattr(reviews_mod.ReviewRepository,
                            "hide_from_own_history", repo.hide_from_own_history)
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(5073758941, ["submitter"])
        client = await _client(app)
        try:
            resp = await client.delete(
                "/api/v1/me/submissions/13",
                headers={"Authorization": f"Bearer {token}"})
            assert resp.status == 200
            assert (await resp.json())["data"]["hidden"] is True
            repo.hide_from_own_history.assert_awaited_once_with(13, 5073758941)
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_in_flight_returns_409(self, monkeypatch):
        from telepost.storage.sqlite import reviews as reviews_mod
        repo = MagicMock()
        repo.hide_from_own_history = AsyncMock(return_value=False)
        repo.get = AsyncMock(return_value={
            "id": 13, "status": "pending", "submitter_user_id": 5073758941})
        monkeypatch.setattr(reviews_mod.ReviewRepository,
                            "hide_from_own_history", repo.hide_from_own_history)
        monkeypatch.setattr(reviews_mod.ReviewRepository, "get", repo.get)
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(5073758941, ["submitter"])
        client = await _client(app)
        try:
            resp = await client.delete(
                "/api/v1/me/submissions/13",
                headers={"Authorization": f"Bearer {token}"})
            assert resp.status == 409
            body = await resp.json()
            assert body["error"]["code"] == "submission_in_flight"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_foreign_or_missing_returns_404(self, monkeypatch):
        from telepost.storage.sqlite import reviews as reviews_mod
        repo = MagicMock()
        repo.hide_from_own_history = AsyncMock(return_value=False)
        repo.get = AsyncMock(return_value=None)
        monkeypatch.setattr(reviews_mod.ReviewRepository,
                            "hide_from_own_history", repo.hide_from_own_history)
        monkeypatch.setattr(reviews_mod.ReviewRepository, "get", repo.get)
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(5073758941, ["submitter"])
        client = await _client(app)
        try:
            resp = await client.delete(
                "/api/v1/me/submissions/13",
                headers={"Authorization": f"Bearer {token}"})
            assert resp.status == 404
        finally:
            await client.close()


class TestDeleteAllMySubmissions:
    @pytest.mark.asyncio
    async def test_requires_auth(self, monkeypatch):
        app, _ = _make_app(monkeypatch, None)
        client = await _client(app)
        try:
            resp = await client.delete("/api/v1/me/submissions")
            assert resp.status == 401
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_hides_only_terminal_owned_rows(self, monkeypatch):
        from telepost.storage.sqlite import reviews as reviews_mod
        repo = AsyncMock(return_value=4)
        monkeypatch.setattr(reviews_mod.ReviewRepository,
                            "hide_all_from_own_history", repo)
        app, _ = _make_app(monkeypatch, _SUBMITTER)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(5073758941, ["submitter"])
        client = await _client(app)
        try:
            resp = await client.delete(
                "/api/v1/me/submissions",
                headers={"Authorization": f"Bearer {token}"})
            assert resp.status == 200
            assert (await resp.json())["data"] == {"hidden": 4}
            repo.assert_awaited_once_with(5073758941)
        finally:
            await client.close()


class TestReviewRBAC:
    @pytest.mark.asyncio
    async def test_submitter_cannot_list_queue(self, monkeypatch):
        app, _ = _make_app(monkeypatch, _SUBMITTER, reviewer=False)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(5073758941, ["submitter"])
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/reviews",
                                    headers={"Authorization": f"Bearer {token}"})
            assert resp.status == 403
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_reviewer_can_list_queue(self, monkeypatch):
        from services import review_service as review_service_mod

        app, _ = _make_app(monkeypatch, _REVIEWER, reviewer=True)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(200, ["submitter", "reviewer"])
        client = await _client(app)
        try:
            with patch.object(
                review_service_mod.ReviewService,
                "list_pending",
                AsyncMock(return_value={"items": [], "next_cursor": None}),
            ):
                resp = await client.get("/api/v1/reviews",
                                        headers={"Authorization": f"Bearer {token}"})
                assert resp.status == 200
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_submitter_cannot_approve(self, monkeypatch):
        app, _ = _make_app(monkeypatch, _SUBMITTER, reviewer=False)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(5073758941, ["submitter"])
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/reviews/1/approve",
                json={"spoiler": False},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status == 403
        finally:
            await client.close()

class TestMiniAppReadonlyExemption:
    @pytest.mark.asyncio
    async def test_miniapp_reviewer_can_approve_even_in_readonly_mode(self, monkeypatch):
        """A human Mini App review action is not gated by the MCP/API read-only
        automation switch (TELEPOST_REVIEW_API_MODE=readonly)."""
        from services import review_service as review_service_mod

        monkeypatch.setenv("TELEPOST_REVIEW_API_MODE", "readonly")
        app, _ = _make_app(monkeypatch, _REVIEWER, reviewer=True)
        sync_card = AsyncMock()
        monkeypatch.setattr("handlers.review.restore_review_card", sync_card)
        monkeypatch.setenv("MINIAPP_SESSION_SECRET", "s" * 40)
        token = _session_token(100, ["submitter", "reviewer", "admin"])
        client = await _client(app)
        try:
            with patch.object(
                review_service_mod.ReviewService,
                "approve",
                AsyncMock(return_value=review_service_mod.ActionResult(
                    7, "published", False, 1, "https://t.me/c/1/1",
                )),
            ):
                resp = await client.post(
                    "/api/v1/reviews/7/approve",
                    json={"spoiler": False},
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert resp.status == 200
                sync_card.assert_awaited_once()
                assert sync_card.call_args.args[1] == 7
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_api_token_write_still_blocked_in_readonly_mode(self, monkeypatch):
        """API-token (automation) writes remain blocked when the mode is readonly."""
        monkeypatch.setenv("TELEPOST_REVIEW_API_MODE", "readonly")
        monkeypatch.setenv("OWNER_ID", "5073758941")
        app, _ = _make_app(monkeypatch, _SUBMITTER, reviewer=False)
        token_row = {"id": 1, "telegram_user_id": 5073758941, "name": "owner-token"}
        monkeypatch.setattr(api_server, "authenticate",
                            AsyncMock(return_value=token_row))
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/reviews/7/approve",
                json={"spoiler": False},
                headers={"Authorization": "Bearer tp_ownertoken"},
            )
            assert resp.status == 403
            body = await resp.json()
            assert body["error"]["code"] == "permission_denied"
        finally:
            await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [False, True])
async def test_review_projection_failure_never_retries_or_masks_action(monkeypatch, failed):
    from services.review_service import ReviewStateError
    sync_card = AsyncMock(side_effect=RuntimeError("card edit failed"))
    monkeypatch.setattr("handlers.review.restore_review_card", sync_card)
    action = AsyncMock(return_value="published")
    if failed:
        action.side_effect = ReviewStateError("already resolved")
        with pytest.raises(ReviewStateError, match="already resolved"):
            await api_server._sync_review_action(object(), 7, action())
    else:
        assert await api_server._sync_review_action(object(), 7, action()) == "published"
    action.assert_awaited_once()
    sync_card.assert_awaited_once()
