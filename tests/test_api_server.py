"""
HTTP API（/api/v1）测试：鉴权、校验、投稿流转、路由转发
"""
import os
import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from utils import api_server
from utils.cache import TTLCache
_TOKEN_ROW = {"id": 1, "telegram_user_id": 5073758941, "name": "script", "created_at": 1.0}
_SERVICE_PRINCIPAL = {
    "kind": "service", "telegram_user_id": 5073758941, "name": "script",
    "username": "", "display_name": "", "roles": None, "surface": "api",
    "token_id": 1, "token_name": "script", "actor_subject": "api_token:1",
}
_MINIAPP_PRINCIPAL = {
    "kind": "user", "telegram_user_id": 5073758941, "name": "human",
    "username": "human", "display_name": "Human", "roles": None,
    "surface": "mini_app", "actor_subject": "telegram:5073758941",
}


def _make_app(monkeypatch, authenticate_return, principal=None):
    """构建挂载 API 路由的应用；authenticate 按测试需要打桩。

    When ``principal`` is given (a Mini App / service principal dict) the whole
    identity resolver is stubbed so the admission decision can be tested
    explicitly by source trust.
    """
    token_row = {"id": 1, "telegram_user_id": 5073758941, "name": "script", "created_at": 1.0}
    monkeypatch.setattr(
        api_server, "authenticate",
        AsyncMock(return_value=authenticate_return),
    )
    if principal is not None:
        monkeypatch.setattr(
            api_server, "_resolve_principal",
            AsyncMock(return_value=principal),
        )
    publish_mock = AsyncMock(return_value={
        "status": "published", "message_id": 123,
        "link": "https://t.me/c/1/123", "media_count": 1, "document_count": 0,
    })
    monkeypatch.setattr("handlers.publish.publish_from_files", publish_mock)
    monkeypatch.setattr(api_server, "_rate_cache", TTLCache(default_ttl=3600, max_size=4096))
    # A review-required source cannot be admitted without a review group, so the
    # endpoint fails closed with 409 before any parsing (see
    # tests/test_review_chat_contract.py for the unconfigured-admission contract).
    # Every other API test therefore models production: a configured review chat.
    monkeypatch.setattr(api_server, "REVIEW_CHAT_ID", -1001234567890)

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


class TestHealth:
    @pytest.mark.asyncio
    async def test_health_public(self, monkeypatch):
        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/health")
            assert resp.status == 200
            data = await resp.json()
            assert data["ok"] is True
            assert data["data"]["api_version"] == api_server.API_VERSION
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_health_exposes_durable_inbox_depth(self, monkeypatch, tmp_path):
        """§durable-inbox observability: pending depth + oldest age + recent
        dead-letters are readable over HTTP (SSH-less production diagnosis)."""
        from database import db_manager as dbm
        from telepost.storage.sqlite.inbox import InboxRepository
        monkeypatch.setattr(dbm, "DB_PATH", str(tmp_path / "inbox.db"))
        await dbm.init_db()
        repo = InboxRepository()
        await repo.receive(1001, '{"u": 1}')
        await repo.receive(1002, '{"u": 2}')
        await repo.mark_dead(1002, now=time.time(), error="TestError")

        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/health")
            assert resp.status == 200
            inbox = (await resp.json())["data"]["inbox"]
            assert inbox["pending"] == 1
            assert inbox["oldest_age_seconds"] is not None
            assert inbox["dead_24h"] == 1
        finally:
            await client.close()


class TestAuth:
    @pytest.mark.asyncio
    async def test_endpoints_require_token(self, monkeypatch):
        app, _ = _make_app(monkeypatch, None)  # authenticate → None
        client = await _client(app)
        try:
            assert (await client.get("/api/v1/me")).status == 401
            assert (await client.post("/api/v1/submissions", data={"tags": "x"})).status == 401
            bad = await client.get("/api/v1/me", headers={"Authorization": "Bearer tp_bad"})
            assert bad.status == 401
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_me_returns_quota(self, monkeypatch):
        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            resp = await client.get("/api/v1/me", headers={"Authorization": "Bearer tp_ok"})
            assert resp.status == 200
            data = await resp.json()
            assert data["data"]["telegram_user_id"] == 5073758941
            assert data["data"]["rate_limit_per_hour"] == api_server.SUBMIT_LIMIT_PER_HOUR
        finally:
            await client.close()


class TestSubmission:
    @pytest.mark.asyncio
    async def test_happy_path(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"fake-image-bytes", filename="photo.jpg", content_type="image/jpeg")
            form.add_field("tags", "测试, API")
            form.add_field("title", r"标题\n副标题")
            form.add_field("note", r"第一行\r\n第二行\n第三行")
            form.add_field("anonymous", "true")
            resp = await client.post(
                "/api/v1/submissions", data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 201
            data = await resp.json()
            assert data["ok"] is True
            assert data["data"]["status"] == "published"
            assert data["data"]["message_id"] == 123

            assert publish_mock.call_count == 1
            bot_arg, files = publish_mock.call_args.args
            kwargs = publish_mock.call_args.kwargs
            await asyncio.sleep(0)
            assert not os.path.exists(files[0]["path"])
            assert list((tmp_path / "data" / "api_uploads").iterdir()) == []
            assert files[0]["kind"] == "photo"
            assert kwargs["tags"].startswith("#")
            assert kwargs["title"] == "标题\n副标题"
            assert kwargs["note"] == "第一行\n第二行\n第三行"
            assert kwargs["anonymous"] is True
            assert "target_id" not in kwargs
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_requires_tags(self, monkeypatch):
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                data={"files": b"x", "tags": ""},
            )
            assert resp.status == 400
            assert (await resp.json())["error"]["code"] == "invalid_tags"
            publish_mock.assert_not_called()
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_rate_limit(self, monkeypatch):
        monkeypatch.setattr(api_server, "SUBMIT_LIMIT_PER_HOUR", 1)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            headers = {"Authorization": "Bearer tp_ok"}
            r1 = await client.post("/api/v1/submissions", headers=headers,
                                   data={"files": b"x", "tags": "t"})
            r2 = await client.post("/api/v1/submissions", headers=headers,
                                   data={"files": b"y", "tags": "t"})
            assert r1.status == 201
            assert r2.status == 429
            assert (await r2.json())["error"]["code"] == "rate_limited"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_invalid_link(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                data={"files": b"x", "tags": "t", "link": "ftp://bad"},
            )
            assert resp.status == 400
            assert (await resp.json())["error"]["code"] == "invalid_link"
            await asyncio.sleep(0)
            assert list((tmp_path / "data" / "api_uploads").iterdir()) == []
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_failed_publish_cleans_upload_directory(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        publish_mock.side_effect = RuntimeError("telegram unavailable")
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field(
                "files",
                b"temporary-image",
                filename="photo.jpg",
                content_type="image/jpeg",
            )
            form.add_field("tags", "Pixiv")
            resp = await client.post(
                "/api/v1/submissions",
                data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            # Infrastructure/telegram failure -> formal retryable_failure ACK
            # (503). The server did not auto-resend; client may query lookup.
            assert resp.status == 503
            body = await resp.json()
            assert body["data"]["business_status"] == "retryable_failure"
            uploaded_path = publish_mock.call_args.args[1][0]["path"]
            await asyncio.sleep(0)
            assert not os.path.exists(uploaded_path)
            assert list((tmp_path / "data" / "api_uploads").iterdir()) == []
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_rejects_files_over_aggregate_limit_and_cleans_uploads(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(api_server, "MAX_FILE_BYTES", 20)
        monkeypatch.setattr(api_server, "MAX_TOTAL_FILE_BYTES", 10)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"123456", filename="one.jpg", content_type="image/jpeg")
            form.add_field("files", b"abcdef", filename="two.jpg", content_type="image/jpeg")
            form.add_field("tags", "Pixiv")
            resp = await client.post(
                "/api/v1/submissions",
                data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 413
            assert (await resp.json())["error"]["code"] == "request_too_large"
            await asyncio.sleep(0)
            assert list((tmp_path / "data" / "api_uploads").iterdir()) == []
            publish_mock.assert_not_called()
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_review_mode_queues_without_publishing(self, monkeypatch):
        monkeypatch.setattr(api_server, "_resolve_principal",
                            AsyncMock(return_value=_SERVICE_PRINCIPAL))
        queue_mock = AsyncMock(return_value={
            "status": "pending_review", "review_id": 42,
            "media_count": 1, "document_count": 0,
        })
        monkeypatch.setattr("handlers.review.queue_review_from_files", queue_mock)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"fake-image", filename="photo.jpg", content_type="image/jpeg")
            form.add_field("tags", "Pixiv")
            form.add_field("idempotency_key", "pixiv:123")
            form.add_field("target_id", "daily-pixiv")
            resp = await client.post(
                "/api/v1/submissions", data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 201
            data = await resp.json()
            assert data["data"]["status"] == "pending_review"
            assert data["data"]["review_id"] == 42
            queue_mock.assert_awaited_once()
            assert queue_mock.call_args.kwargs["idempotency_key"] == "pixiv:123"
            assert queue_mock.call_args.kwargs["target_id"] == "daily-pixiv"
            publish_mock.assert_not_called()
        finally:
            await client.close()

    async def test_generic_provenance_fields_are_passed_and_bounded(self, monkeypatch):
        monkeypatch.setattr(api_server, "_resolve_principal",
                            AsyncMock(return_value=_SERVICE_PRINCIPAL))
        queue_mock = AsyncMock(return_value={"status": "pending_review", "review_id": 7})
        monkeypatch.setattr("handlers.review.queue_review_from_files", queue_mock)
        app, _publish = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"fake-image", filename="photo.jpg", content_type="image/jpeg")
            form.add_field("tags", "Pixiv")
            # Any client may send a free-form readable label + opaque ref + time.
            form.add_field("source_label", "PixivFlow · 每日推荐")
            form.add_field("source_ref", "daily-ranking@2026-09-08T1000")
            form.add_field("scheduled_at", "2026-09-08T10:00:00+08:00")
            resp = await client.post(
                "/api/v1/submissions", data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 201
            kw = queue_mock.call_args.kwargs
            assert kw["source_label"] == "PixivFlow · 每日推荐"
            assert kw["source_ref"] == "daily-ranking@2026-09-08T1000"
            assert kw["scheduled_at"] == "2026-09-08T10:00:00+08:00"
        finally:
            await client.close()

    async def test_provenance_defaults_to_empty_when_absent(self, monkeypatch):
        monkeypatch.setattr(api_server, "_resolve_principal",
                            AsyncMock(return_value=_SERVICE_PRINCIPAL))
        queue_mock = AsyncMock(return_value={"status": "pending_review", "review_id": 8})
        monkeypatch.setattr("handlers.review.queue_review_from_files", queue_mock)
        app, _publish = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"fake-image", filename="photo.jpg", content_type="image/jpeg")
            form.add_field("tags", "Art")
            resp = await client.post(
                "/api/v1/submissions", data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 201
            kw = queue_mock.call_args.kwargs
            assert kw["source_label"] == ""
            assert kw["source_ref"] == ""
            assert kw["scheduled_at"] == ""
        finally:
            await client.close()

    async def test_source_label_is_length_bounded(self, monkeypatch):
        from utils.api_server import _fields_source_label
        long = "x" * 500
        assert _fields_source_label({"source_label": long}) == "x" * 80


class TestNotification:
    @pytest.mark.asyncio
    async def test_pending_notice_is_retryable_until_telegram_ack(self, monkeypatch, tmp_path):
        from database import db_manager
        monkeypatch.setattr(db_manager, "DB_PATH", str(tmp_path / "notifications.db"))
        await db_manager.init_db()
        monkeypatch.setattr(api_server, "REVIEW_CHAT_ID", -100123)
        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        headers = {"Authorization": "Bearer tp_ok"}
        payload = {"text": "Schedule timed out", "idempotency_key": "fixture:timeout"}
        owner = _TOKEN_ROW["telegram_user_id"]
        await db_manager.claim_api_notification(owner, payload["idempotency_key"])
        try:
            pending = await client.post("/api/v1/notifications", headers=headers, json=payload)
            assert pending.status == 503
            assert (await pending.json())["error"]["code"] == "notification_pending"
            assert not await db_manager.api_notification_sent(owner, payload["idempotency_key"])

            await db_manager.release_api_notification(owner, payload["idempotency_key"])
            retry = await client.post("/api/v1/notifications", headers=headers, json=payload)
            assert retry.status == 201
            replay = await client.post("/api/v1/notifications", headers=headers, json=payload)
            assert (await replay.json())["data"]["status"] == "duplicate"
            assert await db_manager.api_notification_sent(owner, payload["idempotency_key"])
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_sends_idempotent_review_chat_notice(self, monkeypatch, tmp_path):
        from database import db_manager
        monkeypatch.setattr(db_manager, "DB_PATH", str(tmp_path / "notifications.db"))
        await db_manager.init_db()
        monkeypatch.setattr(api_server, "REVIEW_CHAT_ID", -100123)
        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            headers = {"Authorization": "Bearer tp_ok"}
            payload = {"text": "PixivFlow 没有候选", "idempotency_key": "empty:today"}
            first = await client.post("/api/v1/notifications", headers=headers, json=payload)
            second = await client.post("/api/v1/notifications", headers=headers, json=payload)
            assert first.status == 201
            assert (await first.json())["data"]["status"] == "notified"
            assert second.status == 201
            assert (await second.json())["data"]["status"] == "duplicate"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_notification_requires_auth(self, monkeypatch):
        monkeypatch.setattr(api_server, "REVIEW_CHAT_ID", -100123)
        app, _ = _make_app(monkeypatch, None)
        client = await _client(app)
        try:
            assert (await client.post("/api/v1/notifications", json={"text": "x"})).status == 401
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_notification_state_failure_is_structured(self, monkeypatch):
        monkeypatch.setattr(api_server, "REVIEW_CHAT_ID", -100123)
        monkeypatch.setattr(
            api_server,
            "claim_api_notification",
            AsyncMock(side_effect=RuntimeError("database busy")),
        )
        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            response = await client.post(
                "/api/v1/notifications",
                headers={"Authorization": "Bearer tp_ok"},
                json={"text": "x", "idempotency_key": "busy"},
            )
            assert response.status == 503
            assert (await response.json())["error"]["code"] == "notification_state_failed"
        finally:
            await client.close()


class TestFileIdDirect:
    """file_id 直投（JSON body）分支"""

    @pytest.mark.asyncio
    async def test_happy_path(self, monkeypatch):
        file_id_mock = AsyncMock(return_value={
            "status": "published", "message_id": 777,
            "link": "https://t.me/c/1/777", "media_count": 2, "document_count": 0,
        })
        monkeypatch.setattr("handlers.publish.publish_from_file_ids", file_id_mock)
        app, _ = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={
                    "media": [
                        {"type": "photo", "file_id": "AAA"},
                        {"type": "video", "file_id": "BBB"},
                    ],
                    "tags": "测试",
                    "title": "直投标题",
                    "anonymous": True,
                },
            )
            assert resp.status == 201
            data = await resp.json()
            assert data["data"]["message_id"] == 777

            file_id_mock.assert_called_once()
            kwargs = file_id_mock.call_args.kwargs
            assert kwargs["anonymous"] is True
            # Direct publish now carries idempotency/dedupe identity through so
            # an ACK loss / retry cannot re-post to the channel.
            assert kwargs["target_id"] == ""
            assert kwargs["work_type"] == ""
            assert kwargs["work_id"] == ""
            assert file_id_mock.call_args.args[1][0]["file_id"] == "AAA"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_idempotency_fields_passed_through(self, monkeypatch):
        file_id_mock = AsyncMock(return_value={"status": "published", "message_id": 1})
        monkeypatch.setattr("handlers.publish.publish_from_file_ids", file_id_mock)
        app, _ = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={
                    "media": [{"type": "photo", "file_id": "A"}],
                    "tags": "t",
                    "idempotency_key": "pixivflow:bot1:illustration:55:slot:t1",
                    "target_id": "bot1",
                    "work_type": "illustration",
                    "pixiv_id": "55",
                },
            )
            assert resp.status == 201
            kwargs = file_id_mock.call_args.kwargs
            assert kwargs["idempotency_key"] == "pixivflow:bot1:illustration:55:slot:t1"
            assert kwargs["target_id"] == "bot1"
            assert kwargs["work_type"] == "illustration"
            # Legacy wire field pixiv_id still maps onto the domain work_id.
            assert kwargs["work_id"] == "55"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_invalid_media_type(self, monkeypatch):
        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={"media": [{"type": "sticker", "file_id": "AAA"}]},
            )
            assert resp.status == 400
            assert (await resp.json())["error"]["code"] == "invalid_media"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_missing_media_and_documents(self, monkeypatch):
        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={"tags": "t"},
            )
            assert resp.status == 400
            assert (await resp.json())["error"]["code"] == "missing_media"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_documents_only(self, monkeypatch):
        file_id_mock = AsyncMock(return_value={
            "status": "published", "message_id": 55,
            "link": "https://t.me/c/1/55", "media_count": 0, "document_count": 1,
        })
        monkeypatch.setattr("handlers.publish.publish_from_file_ids", file_id_mock)
        app, _ = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={"documents": [{"file_id": "DDD", "filename": "report.pdf"}], "tags": "t"},
            )
            assert resp.status == 201
            kwargs = file_id_mock.call_args.kwargs
            assert file_id_mock.call_args.args[2][0]["filename"] == "report.pdf"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_review_mode_queues_file_ids(self, monkeypatch):
        queue_mock = AsyncMock(return_value={
            "status": "pending_review", "review_id": 7,
            "media_count": 1, "document_count": 0,
        })
        monkeypatch.setattr("handlers.review.queue_review_from_file_ids", queue_mock)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={
                    "media": [{"type": "photo", "file_id": "AAA"}],
                    "tags": "Pixiv",
                    "idempotency_key": "pixiv:456",
                    "target_id": "daily-pixiv",
                },
            )
            assert resp.status == 201
            assert (await resp.json())["data"]["status"] == "pending_review"
            queue_mock.assert_awaited_once()
            assert queue_mock.call_args.kwargs["idempotency_key"] == "pixiv:456"
            assert queue_mock.call_args.kwargs["target_id"] == "daily-pixiv"
            publish_mock.assert_not_called()
        finally:
            await client.close()


class TestBlockedFileTypes:
    """§file-type-policy — API / Mini App 投稿与 Bot 私聊共用同一套黑名单。"""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mime", ["application/x-msdownload", "image/png", "audio/mpeg"])
    async def test_multipart_blocked_executable_rejected(self, monkeypatch, mime):
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"MZ-fake", filename="virus.exe",
                           content_type=mime)
            form.add_field("tags", "test")
            resp = await client.post(
                "/api/v1/submissions", data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 400
            body = await resp.json()
            assert body["error"]["code"] == "blocked_file_type"
            publish_mock.assert_not_called()
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_multipart_blocked_archive_rejected(self, monkeypatch):
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"PK-fake", filename="bundle.zip",
                           content_type="application/zip")
            form.add_field("tags", "test")
            resp = await client.post(
                "/api/v1/submissions", data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 400
            assert (await resp.json())["error"]["code"] == "blocked_file_type"
            publish_mock.assert_not_called()
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_multipart_text_document_still_allowed(self, monkeypatch):
        """黑名单只拦危险类型，TXT 等文本文档照常受理。"""
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"hello", filename="note.txt",
                           content_type="text/plain")
            form.add_field("tags", "test")
            resp = await client.post(
                "/api/v1/submissions", data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 201
            publish_mock.assert_awaited_once()
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_json_documents_blocked_by_filename(self, monkeypatch):
        """JSON file_id 路径：附文件名时执行同一黑名单。"""
        file_id_mock = AsyncMock(return_value={
            "status": "published", "message_id": 55,
            "media_count": 0, "document_count": 1,
        })
        monkeypatch.setattr("handlers.publish.publish_from_file_ids", file_id_mock)
        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={
                    "documents": [{"file_id": "BBB", "filename": "evil.bat"}],
                    "tags": "test",
                },
            )
            assert resp.status == 400
            assert (await resp.json())["error"]["code"] == "blocked_file_type"
            file_id_mock.assert_not_called()
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_json_documents_without_filename_rejected(self, monkeypatch):
        """Missing metadata cannot bypass the enabled file policy."""
        file_id_mock = AsyncMock(return_value={
            "status": "published", "message_id": 55,
            "media_count": 0, "document_count": 1,
        })
        monkeypatch.setattr("handlers.publish.publish_from_file_ids", file_id_mock)
        app, _ = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={
                    "documents": [{"file_id": "BBB"}],
                    "tags": "test",
                },
            )
            assert resp.status == 400
            assert (await resp.json())["error"]["code"] == "file_metadata_required"
            file_id_mock.assert_not_called()
        finally:
            await client.close()
    """Step 10 — TelePost 只吃最小 media_assets 契约，不再吞 PixivFlow 全部字段。

    JSON /api/v1/submissions 现在可附带 media_assets（asset_id/source_url），
    落库到 media_asset_refs（按 review_chain_id），并按审核记录可读回。
    """

    @staticmethod
    async def _seed_review_row(review_id: int, chain_id: str,
                               media_json: str = "[]") -> None:
        from database import db_manager
        async with db_manager.get_db() as conn:
            await conn.execute(
                "INSERT INTO pending_reviews "
                "(id, idempotency_key, status, user_id, media_json, documents_json, "
                " review_chat_id, created_at, updated_at, review_chain_id) "
                "VALUES (?, ?, 'pending', 5073758941, ?, '[]', '-100123', ?, ?, ?)",
                (review_id, f"chain-{review_id}", media_json,
                 __import__("time").time(), __import__("time").time(), chain_id),
            )
            await conn.commit()

    @pytest.mark.asyncio
    async def test_media_assets_invalid_returns_400(self, monkeypatch, tmp_path):
        from database import db_manager
        monkeypatch.setattr(db_manager, "DB_PATH", str(tmp_path / "assets.db"))
        await db_manager.init_db()
        app, _ = _make_app(monkeypatch, _TOKEN_ROW, principal=_SERVICE_PRINCIPAL)
        client = await _client(app)
        try:
            bad_payloads = [
                {"media": [{"type": "photo", "file_id": "AAA"}],
                 "media_assets": [{"asset_id": "a1", "kind": "video", "source_url": "https://x/a"}]},
                {"media": [{"type": "photo", "file_id": "AAA"}],
                 "media_assets": [{"asset_id": "", "source_url": "https://x/a"}]},
                {"media": [{"type": "photo", "file_id": "AAA"}],
                 "media_assets": [{"asset_id": "a1", "source_url": "ftp://x/a"}]},
                {"media": [{"type": "photo", "file_id": "AAA"}],
                 "media_assets": [{"asset_id": "a1", "source_url": "https://x/a"},
                                  {"asset_id": "a1", "source_url": "https://x/b"}]},
            ]
            for payload in bad_payloads:
                resp = await client.post(
                    "/api/v1/submissions",
                    headers={"Authorization": "Bearer tp_ok"},
                    json=payload,
                )
                assert resp.status == 400, payload
                body = await resp.json()
                assert body["error"]["code"] == "invalid_media_asset"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_media_assets_persist_and_read_back(self, monkeypatch, tmp_path):
        from database import db_manager
        monkeypatch.setattr(db_manager, "DB_PATH", str(tmp_path / "assets.db"))
        await db_manager.init_db()
        await self._seed_review_row(7, "chain-x")
        queue_mock = AsyncMock(return_value={
            "status": "pending_review", "review_id": 7,
            "media_count": 1, "document_count": 0,
        })
        monkeypatch.setattr("handlers.review.queue_review_from_file_ids", queue_mock)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW, principal=_SERVICE_PRINCIPAL)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={
                    "media": [{"type": "photo", "file_id": "AAA"}],
                    "media_assets": [
                        {"asset_id": "pixiv-001", "kind": "image",
                         "source_url": "https://i.pximg.net/a.jpg", "mime_type": "image/jpeg"},
                        {"asset_id": "pixiv-002", "kind": "image",
                         "source_url": "https://i.pximg.net/b.png"},
                    ],
                    "tags": "Pixiv",
                },
            )
            assert resp.status == 201
            data = (await resp.json())["data"]
            assert data["status"] == "pending_review"
            queue_mock.assert_awaited_once()
            publish_mock.assert_not_called()

            # DB landed
            from telepost.storage.sqlite import media_assets as ma
            refs = await ma.list_for_chain("chain-x")
            assert [r.asset_id for r in refs] == ["pixiv-001", "pixiv-002"]
            assert all(r.kind == "image" for r in refs)
            assert refs[0].mime_type == "image/jpeg"

            # Read back through the review API
            monkeypatch.setattr(
                api_server, "_review_auth",
                AsyncMock(return_value=({"telegram_user_id": 1, "name": "x", "scope": "review"}, None)),
            )
            view = await client.get("/api/v1/reviews/7", headers={"Authorization": "Bearer rt"})
            assert view.status == 200
            payload = (await view.json())["data"]
            assert payload["media_assets"] == [
                {"asset_id": "pixiv-001", "kind": "image",
                 "source_url": "https://i.pximg.net/a.jpg", "mime_type": "image/jpeg",
                 "file_id": "", "file_unique_id": ""},
                {"asset_id": "pixiv-002", "kind": "image",
                 "source_url": "https://i.pximg.net/b.png", "mime_type": "",
                 "file_id": "", "file_unique_id": ""},
            ]
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_multipart_media_assets_persist(self, monkeypatch, tmp_path):
        from database import db_manager
        monkeypatch.setattr(db_manager, "DB_PATH", str(tmp_path / "assets.db"))
        monkeypatch.chdir(tmp_path)
        await db_manager.init_db()
        await self._seed_review_row(7, "chain-x")
        queue_mock = AsyncMock(return_value={
            "status": "pending_review", "review_id": 7,
            "media_count": 1, "document_count": 0,
        })
        monkeypatch.setattr("handlers.review.queue_review_from_files", queue_mock)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"image", filename="p.jpg", content_type="image/jpeg")
            form.add_field("tags", "Pixiv")
            form.add_field("media_assets", json.dumps([
                {"asset_id": "pixiv:1:illust:page-1", "kind": "image",
                 "source_url": "https://i.pximg.net/1.jpg", "mime_type": "image/jpeg"},
            ]))
            resp = await client.post(
                "/api/v1/submissions",
                data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 201
            queue_mock.assert_awaited_once()
            publish_mock.assert_not_called()
            from telepost.storage.sqlite import media_assets as ma
            refs = await ma.list_for_chain("chain-x")
            assert [r.asset_id for r in refs] == ["pixiv:1:illust:page-1"]
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_rerender_endpoint_reviewer_scoped(self, monkeypatch, tmp_path):
        """POST /api/v1/reviews/{id}/rerender — reviewer RBAC + route wiring."""
        from database import db_manager
        monkeypatch.setattr(db_manager, "DB_PATH", str(tmp_path / "rerender_api.db"))
        await db_manager.init_db()
        await self._seed_review_row(7, "chain-rerender-api",
                                    media_json='[{"type":"photo","file_id":"ART"}]')
        app, _ = _make_app(monkeypatch, _TOKEN_ROW)
        # Reviewer, not owner — write-scoped RBAC gate is enforced server-side.
        monkeypatch.setattr(
            api_server, "_review_auth",
            AsyncMock(return_value=({"telegram_user_id": 1, "name": "reviewer",
                                     "scope": "review"}, None)),
        )
        request_rerender = AsyncMock(return_value={
            "outcome": "rerender_success", "new_review_id": 8,
            "current_review_id": 7, "generation": 1,
        })
        monkeypatch.setattr(
            "telepost.application.rerender.request_rerender", request_rerender)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/reviews/7/rerender",
                headers={"Authorization": "Bearer rt"}, json={"callbackKey": "cb-7"},
            )
            assert resp.status == 200
            data = (await resp.json())["data"]
            assert data["outcome"] == "rerender_success"
            request_rerender.assert_awaited_once()
            args, kwargs = request_rerender.call_args
            assert args[0] == 7  # review_id is passed positionally
            assert kwargs["callback_key"] == "cb-7"
            assert kwargs["bot"] is not None
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_multipart_media_assets_invalid_json(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW)
        client = await _client(app)
        try:
            form = __import__("aiohttp").FormData()
            form.add_field("files", b"image", filename="p.jpg", content_type="image/jpeg")
            form.add_field("tags", "Pixiv")
            form.add_field("media_assets", "{not-json")
            resp = await client.post(
                "/api/v1/submissions",
                data=form,
                headers={"Authorization": "Bearer tp_ok"},
            )
            assert resp.status == 400
            body = await resp.json()
            assert body["error"]["code"] == "invalid_media_asset"
            publish_mock.assert_not_called()
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_delivery_plan_endpoint_read_only(self, monkeypatch, tmp_path):
        from database import db_manager
        monkeypatch.setattr(db_manager, "DB_PATH", str(tmp_path / "assets.db"))
        await db_manager.init_db()
        await self._seed_review_row(
            7, "chain-x", media_json='[{"type":"photo","file_id":"AAA"}]'
        )
        queue_mock = AsyncMock(return_value={
            "status": "pending_review", "review_id": 7,
            "media_count": 1, "document_count": 0,
        })
        monkeypatch.setattr("handlers.review.queue_review_from_file_ids", queue_mock)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW, principal=_SERVICE_PRINCIPAL)
        client = await _client(app)
        monkeypatch.setattr(
            api_server, "_review_auth",
            AsyncMock(return_value=({"telegram_user_id": 1, "name": "x", "scope": "review"}, None)),
        )
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={
                    "media": [{"type": "photo", "file_id": "AAA"}],
                    "media_assets": [
                        {"asset_id": "pixiv-001", "kind": "image",
                         "source_url": "https://i.pximg.net/a.jpg"},
                        {"asset_id": "pixiv-002", "kind": "image",
                         "source_url": "https://i.pximg.net/b.png"},
                    ],
                    "tags": "Pixiv",
                },
            )
            assert resp.status == 201
            plan = await client.get(
                "/api/v1/reviews/7/delivery-plan", headers={"Authorization": "Bearer rt"}
            )
            assert plan.status == 200
            data = (await plan.json())["data"]
            assert data["review_id"] == 7
            assert data["strategy"] == "mixed"
            strategies = [e["strategy"] for e in data["entries"]]
            assert strategies == ["telegram_file_id", "remote_url"]
            assert data["entries"][0]["file_id"] == "AAA"
            assert data["entries"][1]["source_url"] == "https://i.pximg.net/b.png"
            publish_mock.assert_not_called()
        finally:
            await client.close()


class TestKindDetection:
    def test_photo(self):
        assert api_server.detect_kind("a.jpg", "image/jpeg") == "photo"

    def test_gif_is_animation(self):
        assert api_server.detect_kind("a.gif", "image/gif") == "animation"

    def test_video(self):
        assert api_server.detect_kind("a.mp4", "video/mp4") == "video"

    def test_audio(self):
        assert api_server.detect_kind("a.mp3", "audio/mpeg") == "audio"

    def test_unknown_is_document(self):
        assert api_server.detect_kind("a.zip", "application/zip") == "document"
        assert api_server.detect_kind("a.bin", "") == "document"


class TestRouterApiRelay:
    @pytest.mark.asyncio
    async def test_api_prefix_stripped(self, monkeypatch):
        import run as run_mod
        from aiohttp import web

        received = {}

        async def fake_v1_me(request):
            received["path"] = request.path
            return web.json_response({"ok": True})

        monkeypatch.setattr(run_mod, "bot_webhook_port", lambda i: 18091 if i == 1 else 18092)

        async def fake_ready(_request):
            return web.json_response({"ready": True})

        bot_app = web.Application()
        bot_app.router.add_get("/api/v1/me", fake_v1_me)
        bot_app.router.add_get("/ready", fake_ready)
        bot_runner = web.AppRunner(bot_app)
        await bot_runner.setup()
        bot_site = web.TCPSite(bot_runner, "127.0.0.1", 18091)
        await bot_site.start()

        router_app = run_mod.build_router_app([1])
        router_runner = web.AppRunner(router_app)
        await router_runner.setup()
        router_site = web.TCPSite(router_runner, "127.0.0.1", 18090)
        await router_site.start()

        try:
            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.get("http://127.0.0.1:18090/api/bot1/v1/me") as resp:
                    assert resp.status == 200
                    assert (await resp.json())["ok"] is True
            assert received["path"] == "/api/v1/me"
        finally:
            await router_runner.cleanup()
            await bot_runner.cleanup()


class TestAdmissionPolicyBySource:
    """§submission-disposition — decision is by source trust, not entry form."""

    @pytest.mark.asyncio
    async def test_miniapp_direct_publishes_and_tags_source(self, monkeypatch):
        file_id_mock = AsyncMock(return_value={
            "status": "published", "message_id": 5,
            "link": "https://t.me/c/1/5", "media_count": 1, "document_count": 0,
        })
        monkeypatch.setattr("handlers.publish.publish_from_file_ids", file_id_mock)
        app, _ = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer ma_v1.x"},
                json={"media": [{"type": "photo", "file_id": "M1"}], "tags": "t"},
            )
            assert resp.status == 201
            assert file_id_mock.call_args.kwargs["source"] == "miniapp"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_miniapp_queues_when_flag_on(self, monkeypatch):
        monkeypatch.setattr("config.settings.MINIAPP_REVIEW_REQUIRED", True)
        queue_mock = AsyncMock(return_value={
            "status": "pending_review", "review_id": 77,
            "media_count": 1, "document_count": 0,
        })
        monkeypatch.setattr("handlers.review.queue_review_from_file_ids", queue_mock)
        app, _ = _make_app(monkeypatch, _TOKEN_ROW, principal=_MINIAPP_PRINCIPAL)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer ma_v1.x"},
                json={"media": [{"type": "photo", "file_id": "M2"}], "tags": "t"},
            )
            assert resp.status == 201
            assert (await resp.json())["data"]["status"] == "pending_review"
            assert queue_mock.call_args.kwargs["source"] == "miniapp"
        finally:
            await client.close()

    @pytest.mark.asyncio
    async def test_api_service_always_reviews_independent_of_flag(self, monkeypatch):
        monkeypatch.setattr("config.settings.MINIAPP_REVIEW_REQUIRED", False)
        queue_mock = AsyncMock(return_value={
            "status": "pending_review", "review_id": 88,
            "media_count": 1, "document_count": 0,
        })
        monkeypatch.setattr("handlers.review.queue_review_from_file_ids", queue_mock)
        app, publish_mock = _make_app(monkeypatch, _TOKEN_ROW, principal=_SERVICE_PRINCIPAL)
        client = await _client(app)
        try:
            resp = await client.post(
                "/api/v1/submissions",
                headers={"Authorization": "Bearer tp_ok"},
                json={"media": [{"type": "photo", "file_id": "A1"}], "tags": "t"},
            )
            assert resp.status == 201
            assert (await resp.json())["data"]["status"] == "pending_review"
            assert queue_mock.call_args.kwargs["source"] == "api"
            publish_mock.assert_not_called()
        finally:
            await client.close()
