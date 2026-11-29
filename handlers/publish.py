"""投稿发布模块（薄 facade）。

历史上本模块同时承载了 Telegram 发布引擎（相册规划、回复链、评论区策略、
不确定投递语义）、API 直投编排、幂等账本和会话发布。这些职责现在分别属于：

* :mod:`telepost.telegram.delivery`  —— planner / executor / sender /
  gateway / discussion / registry（PTB 发布引擎，含 uncertain 语义）；
* :mod:`telepost.application.publication` —— PublicationService（业务编排、
  幂等、正式 PublicationOutcome）；
* :mod:`telepost.application.posts` —— 已发布帖子落库 + 搜索索引；
* :mod:`telepost.storage.sqlite` —— Repository。

本文件只保留：
1. 会话式投稿 handler（解析 update → 调 application → 渲染回复）；
2. 兼容旧调用方/测试的同名 re-export 与紧凑字符串格式转换。

旧式 ``"kind:file_id[:filename]"`` 输入与 raw PTB Message 输出在此边界转换，
新代码内部一律使用 domain 的 MediaItem / DeliveryResult。
"""
from ui.i18n import tr
import json
import logging
import os
import time

from telegram import Update
from telegram.ext import ConversationHandler, CallbackContext

from config.settings import (
    CHANNEL_ID,
)
from telepost.domain.submission import (
    SubmissionDisposition,
    chat_disposition,
)
from database.db_manager import get_db, cleanup_old_data
from models.state import STATE

# --- delivery engine (moved) ----------------------------------------------
from telepost.domain.delivery import (
    DeliveredMessage,
    DeliveryRequest,
    DeliveryResult,
    MediaItem,
    MediaKind,
    ReplyMode,
    SubmissionText,
    TelegramFileId,
    LocalFile,
    RemoteUrl,
)
from telepost.domain.packing import MEDIA_GROUP_CAPACITY
from telepost.telegram.delivery.preparation import (
    PHOTO_MAX_BYTES,
    compress_photo as _compress_photo,
    cleanup_prepared_dicts,
    reclassify_oversized as _reclassify_oversized_items,
)
from telepost.telegram.delivery.sender import (
    PTBSender,
    file_id_of as _file_id_of,
    file_unique_id_of as _file_unique_id_of,
    thumbnail_file_id_of as _thumbnail_file_id,
    timeout_kwargs as _timeout_kwargs,
)
from telepost.telegram.delivery import legacy_runner
from telepost.telegram.delivery.legacy_runner import run_item_batches as _new_run_item_batches
from telepost.telegram.delivery.planner import family_of
from telepost.telegram.delivery.discussion import (
    DiscussionDeliveryError as DiscussionPublishError,
    DiscussionStrategy,
)
from telepost.telegram.delivery.gateway import PTBTelegramDeliveryGateway
from telepost.telegram.delivery.registry import default_registry

logger = logging.getLogger(__name__)

TELEGRAM_SEND_TIMEOUT_SECONDS = max(
    5.0,
    float(os.getenv("TELEGRAM_SEND_TIMEOUT_SECONDS",
                    os.getenv("REVIEW_PREVIEW_TIMEOUT_SECONDS", "120"))),
)
# Capacity-first publication packing: ONE SSOT for the media-group capacity
# (§media-packing). All channel-publish paths read this constant; Telegram's
# hard cap is enforced inside telepost.domain.packing.
CHANNEL_ALBUM_SIZE = MEDIA_GROUP_CAPACITY
CHANNEL_ALBUM_REPLY = os.getenv("CHANNEL_ALBUM_REPLY", "chain").strip().lower()
DISCUSSION_FORWARD_TIMEOUT_SECONDS = max(
    1.0, float(os.getenv("DISCUSSION_FORWARD_TIMEOUT_SECONDS", "10"))
)

# Process-local discussion forward bookkeeping. The authoritative store is now
# ``telepost.telegram.delivery.registry.default_registry``; these module-level
# views remain as test/back-compat seams.
_discussion_forwards = default_registry._forwards
_discussion_waiters = default_registry._waiters
_recent_forwards = default_registry._recent


def _telegram_timeout_kwargs():
    return _timeout_kwargs(TELEGRAM_SEND_TIMEOUT_SECONDS)


def _caption_identity_data(*, tags, title, note, link, spoiler, anonymous,
                           user_id, username, submitter_user_id=None,
                           submitter_username="", submitter_display_name="",
                           source="",
                           media_types=None) -> dict:
    """Caption fields with strict identity semantics (§publication-presentation).

    Only an EXPLICIT submitter (submitter_user_id / submitter_username) may be
    presented as 投稿人. The request identity (``user_id``/``username``) is
    carried for ledger/audit but never leaks into presentation: an API token
    name (e.g. ``submit_Token``) must never appear as the submission author.
    """
    data = {
        "tags": tags, "title": title, "note": note, "link": link,
        "spoiler": "true" if spoiler else "false",
        "anonymous": "true" if anonymous else "false",
        "user_id": user_id, "username": username,
    }
    # Only set the submitter keys when a verified human submitter exists.
    # Without them build_caption has no fallback to show (by design).
    if submitter_user_id:
        data["submitter_user_id"] = submitter_user_id
        data["submitter_username"] = submitter_username or ""
        data["submitter_display_name"] = submitter_display_name or ""
    if source:
        data["source"] = source
    if media_types:
        data["media_types"] = list(media_types)
    return data


# ---- re-exports of the legacy dict engine (shared with review previews) ----
def _is_local_item(item: dict) -> bool:
    return legacy_runner._is_local_item(item)


def _local_input_file(path: str, filename: str):
    return legacy_runner._local_input_file(path, filename)


def _close_item_handle(media):
    legacy_runner._close_item_handle(media)


def _compress_photo_impl(src_path: str, max_bytes: int) -> bool:
    return _compress_photo(src_path, max_bytes)


# Public name kept for tests/importers.
def reclassify_oversized_photos(items: list, *, max_bytes: int = PHOTO_MAX_BYTES) -> list:
    """Oversized dict-items → compress, else reclassify as document.

    Accepts/returns the legacy dict shape
    ``{"kind", "path"?, "file_id"?, "filename"?}``.
    """
    domain_items = _reclassify_oversized_items(_items_from_dicts(items), max_bytes=max_bytes)
    return _dicts_from_items(domain_items, preserve=items)


def _media_kwargs(item: dict, caption) -> dict:
    return legacy_runner._media_kwargs(item, caption)


def _album_input_media(item: dict, caption):
    return legacy_runner._album_input_media(item, caption)


def _item_batches(items: list, album_size: int):
    return legacy_runner.item_batches(items, album_size)


async def _run_item_batches(items, *, caption, album_size,
                            send_one, send_album, fallback_single=True,
                            anchor_id=None, reply_mode="chain", on_sent=None):
    return await legacy_runner.run_item_batches(
        items,
        caption=caption,
        album_size=album_size,
        send_one=send_one,
        send_album=send_album,
        fallback_single=fallback_single,
        anchor_id=anchor_id,
        reply_mode=reply_mode,
        on_sent=on_sent,
    )


# ---- compact string ↔ domain item conversions ----------------------------
def _kinds_from_chat_items(media_list, doc_list):
    """Attachment kind names from the chat session compact format.

    Session items are ``kind:file_id`` strings (media) plus document
    descriptors; the kinds decide media presentation (§publication-presentation).
    """
    from telepost.domain import presentation

    kinds = []
    for item in media_list or []:
        if isinstance(item, str) and ":" in item:
            kinds.append(item.split(":", 1)[0])
        elif isinstance(item, dict):
            kinds.append(item.get("type") or item.get("kind") or "")
        else:
            kinds.append("")
    kinds.extend(["document"] * len(doc_list or []))
    return presentation.media_kinds_from_items(kinds)


def _review_items(media_list, doc_list):
    """Compact session file_id format → review payload dicts."""
    media = []
    for item in media_list:
        kind, file_id = item.split(":", 1)
        media.append({"type": kind, "file_id": file_id})
    documents = []
    for item in doc_list:
        parts = item.split(":", 2)
        file_id = parts[1] if len(parts) >= 2 else parts[0]
        filename = parts[2] if len(parts) >= 3 else "file"
        documents.append({"file_id": file_id, "filename": filename})
    return media, documents


def _normalize_chat_items(media_list, doc_list):
    """Compact "kind:file_id[:filename]" strings → unified item dicts."""
    items = []
    for entry in media_list:
        kind, file_id = entry.split(":", 1)
        items.append({"kind": kind, "file_id": file_id,
                      "spoiler_key": kind in ("photo", "video", "animation")})
    for entry in doc_list:
        parts = entry.split(":", 2)
        file_id = parts[1] if len(parts) >= 2 else parts[0]
        filename = parts[2] if len(parts) >= 3 else "file"
        items.append({"kind": "document", "file_id": file_id, "filename": filename})
    return items


def novel_images_preview_only(work_type, assets, documents) -> bool:
    """PixivFlow novel inline illustrations are preview-only: they never ship
    as Telegram channel media; the TXT document remains the channel item."""
    return (
        str(work_type or "").lower() == "novel"
        and bool(assets)
        and bool(documents)
    )


def _novel_channel_items(assets, documents, cover_ids, *, spoiler=False):
    """Channel items for a novel publication (§novel-cover).

    * every document (TXT, ZIP) keeps the zero-reupload file_id path;
    * the REAL cover (``:novelcover`` asset) becomes the visual root via
      cached file_id or the allowlisted media proxy;
    * inline illustrations never appear here (online reader only).
    Visual items sort first so the packing keeps ``cover root + TXT reply``.
    """
    from telepost.application.delivery_planner import _proxied_source_url
    items = []
    for doc in documents or []:
        file_id = str(doc.get("file_id") or "").strip()
        if not file_id:
            continue
        items.append(MediaItem.file_id(
            "document", file_id, spoiler=spoiler,
            filename=doc.get("filename") or "file",
        ))
    for asset in (assets or []):
        if asset.asset_id not in cover_ids:
            continue
        if asset.file_id:
            items.append(MediaItem.file_id(
                "photo", asset.file_id, spoiler=spoiler,
            ))
        else:
            items.append(MediaItem(
                MediaKind.PHOTO,
                RemoteUrl(_proxied_source_url(asset.source_url)),
                spoiler=spoiler,
            ))
    items.sort(key=lambda item: 0 if item.kind is not MediaKind.DOCUMENT else 1)
    return items


def _render_novel_root_card(title, tags):
    """Fallback card for cover-less novels; ``None`` → text-only root."""
    from telepost.application.novel_fallback_card import (
        render_novel_fallback_card,
    )
    return render_novel_fallback_card(title, tags)


def novel_cover_asset_ids(assets) -> set:
    """Canonical asset ids of the novel's REAL cover (§novel-cover).

    PixivFlow marks the cover with the dedicated ``pixiv:<id>:novelcover``
    pixivKind; inline body illustrations keep ``uploadedimage``/``pixivimage``
    ids. Legacy payloads carry no cover asset at all → empty set → the caller
    falls back conservatively instead of promoting body art to a cover.
    """
    from telepost.domain.media import MediaAsset, is_novel_cover_asset
    return {
        asset.asset_id
        for asset in (MediaAsset.coerce(a) for a in (assets or []))
        if is_novel_cover_asset(asset)
    }


def _chat_delivery_with_readonline(chat_items, caption, preview_url, *,
                                      caption_data=None):
    """Legacy chat direct-publish: shape a novel with a Telegraph preview URL.

    Mirrors the application publication layer — the READ_ONLINE action becomes a
    root inline button (``root_navigation``), never a trailing bare-link text
    message (§legacy-bare-link-removed). Returns ``(items, caption,
    root_navigation)`` for :func:`deliver_items_to_chat`; without a preview URL,
    all three pass through unchanged. Multi-document captions still tail the
    album (unchanged behaviour), but no read-online entrance is appended.
    """
    from telepost.domain.navigation import read_online_navigation
    if not caption or not preview_url:
        return chat_items, caption, []
    root_navigation = []
    nav = read_online_navigation(preview_url)
    if nav is not None:
        root_navigation.append(nav)
    if caption_data is not None:
        from telepost.application.publication import channel_caption
        caption = channel_caption(
            {**caption_data, "novel_preview_url": preview_url},
            include_readonline_footer=False,
        )
    move_caption = bool(
        len(chat_items) > 1
        and all(item.get("kind") == "document" for item in chat_items)
    )
    if move_caption:
        caption_item = {"kind": "text", "text": caption}
        return chat_items + [caption_item], None, root_navigation
    return chat_items, caption, root_navigation


def _items_from_dicts(items):
    out = []
    for it in items:
        kind = MediaKind.coerce(it["kind"])
        if it.get("path"):
            source = LocalFile(
                it["path"], it.get("filename") or "file",
                preview_path=it.get("preview_path"),
                original_path=it.get("original_path"),
                temporary=bool(it.get("temporary", False)),
            )
        elif it.get("url"):
            source = RemoteUrl(it["url"], it.get("filename"))
        elif it.get("text") is not None:
            source = SubmissionText(it["text"])
        elif it.get("file_id") is not None:
            source = TelegramFileId(it["file_id"], it.get("filename"))
        else:
            source = TelegramFileId("", it.get("filename"))
        out.append(MediaItem(kind, source, bool(it.get("spoiler", False))))
    return out


def _dicts_from_items(items, *, preserve=None):
    by_kind_name = {}
    return [
        _item_to_dict(item) for item in items
    ]


def _item_to_dict(item: MediaItem) -> dict:
    out = {"kind": item.kind.value, "spoiler": item.spoiler}
    if item.is_submission_text:
        out["text"] = item.source.text
    elif item.is_local:
        out["path"] = item.source.path
        out["filename"] = item.source.filename
        if item.source.preview_path:
            out["preview_path"] = item.source.preview_path
        if item.source.original_path:
            out["original_path"] = item.source.original_path
        if item.source.temporary:
            out["temporary"] = True
    elif isinstance(item.source, RemoteUrl):
        out["url"] = item.source.url
        if item.source.filename:
            out["filename"] = item.source.filename
    else:
        out["file_id"] = item.source.file_id
        if item.source.filename:
            out["filename"] = item.source.filename
    return out


def _channel_message_ids(messages, main_message):
    """Only main-channel message ids; never discussion-chat ids."""
    main_chat_id = getattr(getattr(main_message, "chat", None), "id", None)
    return [
        message.message_id for message in messages
        if main_chat_id is None
        or getattr(getattr(message, "chat", None), "id", main_chat_id) == main_chat_id
    ]


# ---- discussion forward capture (registry backed) -------------------------
def capture_discussion_forward(update):
    """Remember a channel post's auto-forward into the linked discussion."""
    from telepost.telegram.capture import capture_discussion_forward as _cap
    _cap(update)


def _pop_recent_forward(channel_id, channel_msg_id):
    found = default_registry.pop_recent(channel_id, channel_msg_id)
    return found  # (discussion_chat_id, discussion_msg_id) or None


async def _wait_for_discussion_forward(channel_id, message_id):
    return await default_registry.wait_for_forward(
        channel_id, message_id, DISCUSSION_FORWARD_TIMEOUT_SECONDS
    )


async def _scan_recent_forward(channel_id):
    found = await default_registry.scan_recent(channel_id)
    if found is None:
        return None
    source_msg_id, dchat, dmsg = found
    return source_msg_id, dchat, dmsg


async def _delete_message(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
        return True
    except Exception as exc:
        msg = str(exc).lower()
        if "not found" in msg or "message can't be deleted" in msg:
            return True
        logger.exception("回滚删除消息失败 chat=%s msg=%s", chat_id, message_id)
        return False


async def _discussion_rollback(bot, sent):
    clean = True
    # §discussion-failure-isolation: a confirmed channel root (cover) is the
    # successful Publication and is NEVER deleted because the linked-discussion
    # follow-up (anchor/rest) failed. Only discussion-side artifacts are cleaned.
    for chat_id, msg_id in sent.get("rest", []) + sent.get("anchor", []):
        clean = await _delete_message(bot, chat_id, msg_id) and clean
    return clean


# ---- unified delivery entry ----------------------------------------------
def _build_gateway(bot, *, timeout_kwargs=None):
    return PTBTelegramDeliveryGateway(
        bot,
        send_timeout=TELEGRAM_SEND_TIMEOUT_SECONDS,
        album_size=CHANNEL_ALBUM_SIZE,
    )


def _reply_mode_from(reply_mode):
    reply_mode = (reply_mode or CHANNEL_ALBUM_REPLY) or "chain"
    return ReplyMode(reply_mode) if isinstance(reply_mode, str) else reply_mode


async def deliver_items_to_chat(bot, chat_id, items, *, caption, spoiler=False,
                                album_size=CHANNEL_ALBUM_SIZE, timeout_kwargs=None,
                                reply_to_message_id=None, reply_mode=None,
                                root_navigation=None, on_sent=None):
    """统一投递入口（频道发布与审核群预览共用）。

    items: [{"kind": photo|video|animation|audio|document,
             本地文件加 "path"+"filename"；Telegram 资源加 "file_id"(+"filename")}]
    caption 只挂在整条投递第一条消息；返回 (sent_messages, main_message)，
    其中元素是 raw PTB Message（兼容旧调用方）。
    """
    mode = _reply_mode_from(reply_mode)

    if mode is ReplyMode.DISCUSSION and len(items) > 1:
        channel = await bot.get_chat(chat_id)
        if not channel.linked_chat_id:
            raise RuntimeError("频道未关联讨论组，无法把其余图片发到主贴评论区")
        sent, main = await _deliver_discussion(
            bot, channel, items, caption=caption, spoiler=spoiler,
            album_size=album_size, timeout_kwargs=timeout_kwargs,
            root_navigation=root_navigation,
        )
        return sent, main

    domain_items = _items_from_dicts(
        [dict(item, spoiler=item.get("spoiler", spoiler)) for item in items]
    )
    gateway = _build_gateway(bot, timeout_kwargs=timeout_kwargs)
    request = DeliveryRequest(
        chat_id=chat_id,
        items=domain_items,
        caption=caption,
        spoiler=spoiler,
        reply_mode=mode,
        reply_to_message_id=reply_to_message_id,
        album_size=album_size,
        root_navigation=list(root_navigation or []),
    )
    result = await _execute_with_on_sent(gateway, request, on_sent)
    raw_messages = [m.raw for m in result.messages if m.raw is not None]
    if not result.ok:
        known_messages = list(result.known_messages)
        if result.is_uncertain:
            # Preserve the original PTB exception type when known: callers
            # (review approval / tests) distinguish TimedOut from NetworkError
            # and must never retry a possibly-accepted album.
            original = getattr(result, "error", None)
            if original is not None:
                try:
                    original.known_messages = known_messages
                except Exception:
                    pass
                raise original
            from telegram.error import NetworkError
            error = NetworkError(result.reason)
            error.known_messages = known_messages
            raise error
        original = getattr(result, "error", None)
        if original is not None:
            try:
                original.known_messages = known_messages
            except Exception:
                pass
            raise original
        error = RuntimeError(result.reason or "delivery failed")
        error.known_messages = known_messages
        raise error
    return raw_messages, result.main_message.raw


async def _execute_with_on_sent(gateway, request, on_sent):
    """Deliver while mirroring raw messages to the legacy on_sent callback."""
    if on_sent is None:
        return await gateway.deliver(request)

    def _collect(messages):
        on_sent([m.raw for m in messages if m.raw is not None])

    # Chain path: on_sent belongs to the low-level executor; inject via the
    # gateway's chain delivery using the shared executor.
    from telepost.telegram.delivery.executor import execute_plan
    from telepost.telegram.delivery.planner import plan_delivery

    plan = plan_delivery(
        request.items,
        album_size=request.album_size,
        reply_mode=request.reply_mode,
        anchor_message_id=request.reply_to_message_id,
    )
    sender = PTBSender(gateway._bot, request.chat_id,
                       timeouts=gateway._timeouts())
    # Same contract as DeliveryGateway.deliver: root-only navigation (e.g. the
    # READ_ONLINE button) must reach execute_plan, otherwise the on_sent branch
    # silently drops it. execute_plan attaches it to the root message only and
    # never to albums / overflow / discussion replies (§root-only-navigation).
    root_markup = sender._navigation_markup(request.root_navigation)
    return await execute_plan(plan, sender, caption=request.caption,
                              root_reply_markup=root_markup,
                              on_sent=_collect)


async def _deliver_discussion(bot, channel, items, *, caption, spoiler,
                              album_size, timeout_kwargs, root_navigation=None):
    """Shared family-aware discussion strategy, kept on the legacy seams."""
    domain_items = _items_from_dicts([
        dict(item, spoiler=item.get("spoiler", spoiler)) for item in items
    ])
    gateway = _build_gateway(bot, timeout_kwargs=timeout_kwargs)
    strategy = DiscussionStrategy(
        gateway,
        bot,
        waiter=_wait_for_discussion_forward,
        scanner=_scan_recent_forward,
        rollback=lambda sent: _discussion_rollback(bot, sent),
    )
    request = DeliveryRequest(
        chat_id=channel.id,
        items=domain_items,
        caption=caption,
        spoiler=spoiler,
        reply_mode=ReplyMode.DISCUSSION,
        album_size=album_size,
        root_navigation=list(root_navigation or []),
    )
    result = await strategy.deliver(
        request, linked_chat_id=channel.linked_chat_id
    )
    if not result.ok:
        raise DiscussionPublishError(
            result.reason,
            uncertain=result.is_uncertain,
        )
    raw_messages = [m.raw for m in result.messages if m.raw is not None]
    return raw_messages, result.main_message.raw


# ---------------------------------------------------------------------------
# Published-post archival (facade over telepost.application.posts)
# ---------------------------------------------------------------------------
async def save_published_post(user_id, message_id, data, media_list, doc_list,
                              all_message_ids=None):
    """保存已发布帖子到 DB + 搜索索引（兼容旧签名，data 为 row/dict）。"""
    from telepost.application.posts import PublishedPostInput, record_published_post

    def col(name, default=""):
        try:
            if name in data.keys():
                return data[name] if data[name] is not None else default
        except (AttributeError, TypeError):
            if isinstance(data, dict) and name in data:
                return data[name] if data[name] is not None else default
        return default

    username = col("username") or f"user{user_id}"
    post = PublishedPostInput(
        user_id=user_id,
        username=username,
        main_message_id=message_id,
        title=col("title"),
        tags=col("tags"),
        note=col("note"),
        link=col("link"),
        media_compact=list(media_list or []),
        document_compact=list(doc_list or []),
        all_message_ids=list(all_message_ids or []),
        direct_submitter_user_id=col("direct_submitter_user_id", None),
    )
    try:
        return await record_published_post(post)
    except Exception as exc:
        logger.error("保存帖子信息到数据库失败: %s", exc)
        return None


# ---------------------------------------------------------------------------
# API direct publish (publication service seam)
# ---------------------------------------------------------------------------
def _work_id_from_link(link: str) -> str:
    from handlers.review import _work_id_from_link as _impl
    return _impl(link)


# Back-compat alias for older patch seams/tests.
_pixiv_id_from_link = _work_id_from_link


def _link_of(message_id: int) -> str:
    channel = str(CHANNEL_ID)
    if channel.startswith("@"):
        return f"https://t.me/{channel.lstrip('@')}/{message_id}"
    return f"https://t.me/c/{channel.replace('-100', '')}/{message_id}"


async def publish_from_files(bot, files, *, tags="", title="", note="", link="",
                             anonymous=False, spoiler=False, user_id, username="",
                             idempotency_key="", target_id="", work_type="",
                             work_id="", submitter_user_id=None,
                             submitter_username="", submitter_display_name="",
                             source="") -> dict:
    """API 本地文件直投核心：不经 Telegram 会话，直接发频道。"""
    import os as _os
    from telepost.application.publication import (
        PublicationService, PublishCommand,
    )

    key = idempotency_key.strip()[:240]
    pid = (work_id or _work_id_from_link(link or "")).strip()

    items = _items_from_dicts(
        [{"kind": f["kind"], "path": f["path"], "filename": f["filename"],
          "preview_path": f.get("preview_path"), "spoiler": spoiler}
         for f in files]
    )
    data = _caption_identity_data(
        tags=tags, title=title, note=note, link=link, spoiler=spoiler,
        anonymous=anonymous, user_id=user_id, username=username,
        submitter_user_id=submitter_user_id,
        submitter_username=submitter_username,
        submitter_display_name=submitter_display_name, source=source,
    )
    if source == "miniapp":
        data["direct_submitter_user_id"] = submitter_user_id

    service = PublicationService(
        delivery=_LegacyDeliveryPort(bot, reclassify_local=True),
        link_builder=_link_of,
        record_post=_make_post_recorder(data, local=True),
        novel_preview=_build_novel_preview(bot),
    )
    command = PublishCommand(
        chat_id=CHANNEL_ID,
        items=items,
        caption_data=data,
        user_id=user_id,
        spoiler=spoiler,
        username=username,
        idempotency_key=key,
        target_id=target_id,
        work_type=work_type,
        work_id=pid,
        album_size=CHANNEL_ALBUM_SIZE,
        reply_mode=_reply_mode_from(None),
    )
    outcome = await service.publish(command)
    for fobj in files:
        try:
            _os.remove(fobj["path"])
        except OSError:
            pass
    return _outcome_to_legacy(outcome, raise_on_failure=True)


async def publish_from_file_ids(bot, media, documents, *, tags="", title="",
                                note="", link="", anonymous=False, spoiler=False,
                                user_id, username="", idempotency_key="",
                                target_id="", work_type="", work_id="",
                                submitter_user_id=None, submitter_username="",
                                submitter_display_name="", source="",
                                media_assets=None, review_chain_id="") -> dict:
    """API file_id 直投核心：素材已在 Telegram 服务器，零媒体重传。

    When ``media_assets`` is supplied, the Step 11 DeliveryPlanner decides the
    per-asset source (existing file_id caches / local file_id win, otherwise
    canonical remote_url). A confirmed publication records the resulting
    Telegram file_id / file_unique_id back into ``media_asset_refs``
    (Step 12/13 cache).
    """
    from telepost.application.publication import (
        PublicationService, PublishCommand,
    )
    from telepost.application.delivery_planner import plan_review_media
    from telepost.storage.sqlite.media_assets import mark_delivered_for_chain
    from telepost.domain.media import MediaAsset

    key = idempotency_key.strip()[:240]
    pid = (work_id or _work_id_from_link(link or "")).strip()
    assets = [MediaAsset.coerce(a) for a in (media_assets or [])]

    if assets:
        plan = plan_review_media(media, assets, documents=documents, work_id=pid)
        items = plan.to_media_items(spoiler=spoiler)
    else:
        items = _items_from_dicts([
            {"kind": m["type"], "file_id": m["file_id"], "spoiler": spoiler}
            for m in media
        ] + [
            {"kind": "document", "file_id": d["file_id"],
             "filename": d.get("filename") or "file"}
            for d in documents
        ])
    # Novel asset semantics (§novel-cover): inline illustrations are
    # preview-only — they belong on the online reading page, never as channel
    # albums. A REAL cover (canonical ``:novelcover`` asset) IS the channel
    # root; without one, an optional Pillow fallback card takes that role, and
    # if that fails the TXT document stands alone. Delivery can never become
    # empty just because the preview filtering removed images.
    preview_only_novel_images = novel_images_preview_only(
        work_type, assets, documents
    )
    cover_ids = novel_cover_asset_ids(assets) if preview_only_novel_images else set()
    fallback_card_path = None
    if preview_only_novel_images:
        # The planner's positional pairing assumes the last asset and the TXT
        # document are the SAME file. With an explicit cover asset that no
        # longer holds, so novels build their channel items directly: covers
        # become the visual root, TXT/zip stay document replies, inline
        # illustrations are dropped (preview-only).
        items = _novel_channel_items(
            assets, documents, cover_ids, spoiler=spoiler,
        )
        from config.settings import NOVEL_FALLBACK_CARD_ENABLED
        if NOVEL_FALLBACK_CARD_ENABLED and not any(
            item.kind is not MediaKind.DOCUMENT for item in items
        ):
            fallback_card_path = _render_novel_root_card(title, tags)
            if fallback_card_path:
                items.insert(0, MediaItem.local(
                    "photo", fallback_card_path, "novel-card.png",
                    spoiler=spoiler,
                ))
        if not items:
            # Safety net: a channel publication without any item is exactly
            # the "delivery returned no messages" failure class (#130).
            logger.warning(
                "novel payload produced no channel items; keeping full plan"
            )
            items = plan.to_media_items(spoiler=spoiler)
    data = _caption_identity_data(
        tags=tags, title=title, note=note, link=link, spoiler=spoiler,
        anonymous=anonymous, user_id=user_id, username=username,
        submitter_user_id=submitter_user_id,
        submitter_username=submitter_username,
        submitter_display_name=submitter_display_name, source=source,
        media_types=(
            [m.get("type", "") for m in media]
            + ["document"] * len(documents)
        ),
    )
    if source == "miniapp" and not review_chain_id:
        data["direct_submitter_user_id"] = submitter_user_id
    media_compact = [f"{m['type']}:{m['file_id']}" for m in media]
    doc_compact = [
        f"document:{d['file_id']}:{d.get('filename', 'file')}" for d in documents
    ]
    service = PublicationService(
        delivery=_LegacyDeliveryPort(bot),
        link_builder=_link_of,
        record_post=_make_post_recorder(
            data, local=False, media_compact=media_compact,
            doc_compact=doc_compact,
        ),
        novel_preview=_build_novel_preview(bot),
        txt_fetch=_make_txt_fetch(bot),
    )
    command = PublishCommand(
        chat_id=CHANNEL_ID,
        items=items,
        caption_data=data,
        user_id=user_id,
        spoiler=spoiler,
        username=username,
        idempotency_key=key,
        target_id=target_id,
        work_type=work_type,
        work_id=pid,
        album_size=CHANNEL_ALBUM_SIZE,
        reply_mode=_reply_mode_from(None),
    )
    try:
        outcome = await service.publish(command)
        result = _outcome_to_legacy(outcome, raise_on_failure=True)
    finally:
        # The fallback card is a throwaway render; never leak the temp file.
        if fallback_card_path:
            try:
                os.unlink(fallback_card_path)
            except OSError:
                pass
    # Step 12/13: record the confirmed Telegram media facts per canonical asset.
    if assets and review_chain_id and not result.get("reused") and not preview_only_novel_images:
        known_messages = result.get("known_messages") or []
        delivered_refs: list = []
        for index, asset in enumerate(assets):
            if index >= len(known_messages):
                break
            msg = known_messages[index]
            if not msg.get("file_id"):
                continue
            delivered_refs.append({
                "asset_id": asset.asset_id,
                "file_id": msg.get("file_id"),
                "file_unique_id": msg.get("file_unique_id") or "",
            })
        if delivered_refs:
            try:
                await mark_delivered_for_chain(review_chain_id, delivered_refs)
            except Exception:
                logger.exception("记录 TelegramMediaCache 投递结果失败")
    return result


def _build_novel_preview(bot=None):
    """Optional novel preview enrichment, built from operator config.

    Returns ``None`` (feature disabled / no Telegraph token / library not
    installed in this image) — the TXT publication path never depends on it.
    ``bot`` is the current Bot context. The provider uses it only for
    best-effort Telegram ``getMe`` author metadata; failure never disables the
    preview or publication path.
    """
    from config.settings import (
        NOVEL_PREVIEW_ENABLED,
        NOVEL_PREVIEW_MAX_BYTES,
        NOVEL_PREVIEW_TIMEOUT_SECONDS,
        TELEGRAPH_ACCESS_TOKEN,
    )
    if not NOVEL_PREVIEW_ENABLED:
        return None
    from telepost.application.novel_preview import NovelPreviewEnricher
    from telepost.application.telepress_provider import build_telepress_provider

    provider = build_telepress_provider(TELEGRAPH_ACCESS_TOKEN, bot=bot)
    if provider is None:
        return None
    return NovelPreviewEnricher(
        provider,
        enabled=True,
        timeout_seconds=NOVEL_PREVIEW_TIMEOUT_SECONDS,
        max_bytes=NOVEL_PREVIEW_MAX_BYTES,
    )


def _make_txt_fetch(bot):
    """Bound resolver for file_id TXT attachments (Telegram adapter layer).

    Local-file publications need no fetcher; this only serves attachments that
    live on Telegram's servers (review approval / chat direct), where the
    enrichment must download the document to read its text.
    """

    async def fetch(item) -> bytes:
        file_id = item.telegram_file_id
        if not file_id or bot is None:
            return b""
        from telegram.error import NetworkError, BadRequest, TimedOut
        from telepost.domain.novel_preview import TxtReadError
        # GET-only retry: safe to repeat, unlike Telegraph createPage. The
        # enricher imposes the overall deadline including both attempts.
        for attempt in range(2):
            stage = "txt_get_file"
            try:
                tg_file = await bot.get_file(file_id)
                stage = "txt_download"
                raw = await tg_file.download_as_bytearray()
                return bytes(raw or b"")
            except BadRequest as exc:
                raise TxtReadError(f"{stage}_rejected") from exc
            except NetworkError as exc:
                if attempt:
                    code = "timeout" if isinstance(exc, TimedOut) else "network_error"
                    raise TxtReadError(f"{stage}_{code}") from exc
            except Exception as exc:
                raise TxtReadError(f"{stage}_failed") from exc

    return fetch


def _outcome_to_legacy(outcome, *, raise_on_failure):
    if outcome.uncertain:
        # Re-raise the original transport exception when available so callers
        # can distinguish TimedOut from NetworkError; never signal success.
        original = getattr(outcome, "error", None)
        if isinstance(original, BaseException):
            raise original
        from telegram.error import NetworkError
        raise NetworkError(outcome.reason or "delivery uncertain")
    if outcome.status == "failed":
        raise RuntimeError(outcome.reason or "所有消息发送失败")
    result = {
        "status": "published",
        "message_id": outcome.message_id,
        "link": outcome.link,
        "media_count": outcome.media_count,
        "document_count": outcome.document_count,
        "delivery_status": outcome.delivery_status,
    }
    if outcome.reused:
        result["reused"] = True
        result["reuse_reason"] = outcome.reuse_reason
        result["matched_idempotency_key"] = outcome.matched_idempotency_key
    # Step 13 cache capture: expose the confirmed per-message media facts so
    # the delivery adapter can record file_id/file_unique_id per asset.
    if getattr(outcome, "known_messages", None):
        result["known_messages"] = [{
            "message_id": m.message_id,
            "kind": m.kind.value,
            "file_id": m.file_id,
            "file_unique_id": getattr(m, "file_unique_id", None),
        } for m in outcome.known_messages if m.file_id]
    return result


class _LegacyDeliveryPort:
    """Adapt the application-layer DeliveryRequest to the module-level
    ``deliver_items_to_chat`` facade.

    Going through the *module global* (rather than constructing a gateway
    directly) keeps the historical monkeypatch seam working and ensures every
    adapter — chat, review approval and HTTP API — shares the same engine and
    its success / certain-failure / uncertain semantics.
    """

    def __init__(self, bot, *, reclassify_local: bool = False):
        self._bot = bot
        self._reclassify_local = reclassify_local

    async def deliver(self, request: DeliveryRequest) -> DeliveryResult:
        dict_items = _dicts_from_items(list(request.items))
        if self._reclassify_local:
            dict_items = reclassify_oversized_photos(dict_items)
            # Keep domain items aligned with reclassified dict items.
            request.items = _items_from_dicts(dict_items)
        try:
            try:
                raw_messages, raw_main = await deliver_items_to_chat(
                    self._bot, request.chat_id, dict_items,
                    caption=request.caption,
                    spoiler=request.spoiler,
                    album_size=request.album_size,
                    reply_to_message_id=request.reply_to_message_id,
                    reply_mode=request.reply_mode.value,
                    # Root-only inline navigation (e.g. the READ_ONLINE button on a
                    # novel with a Telegraph preview). It must survive the legacy
                    # adapter: dropping it here silently removes the online-reading
                    # entrance from every application-layer publication.
                    root_navigation=request.root_navigation,
                )
            finally:
                cleanup_prepared_dicts(dict_items)
        except Exception as exc:
            uncertain = (
                getattr(exc, "uncertain", False)
                or exc.__class__.__name__ == "NetworkError"
                or "timed out" in str(exc).lower()
                or "network" in str(exc).lower()
            )
            known_messages = getattr(exc, "known_messages", [])
            if uncertain:
                result = DeliveryResult.uncertain(
                    str(exc), known_messages=known_messages
                )
                result.error = exc
                return result
            result = DeliveryResult.failed(
                str(exc), retryable=True, known_messages=known_messages
            )
            result.error = exc
            return result

        fallback_chat = getattr(getattr(raw_main, "chat", None), "id", None)
        logger.info(
            "[delivery] spoiler=%s items=%d sent_messages=%d first_message_id=%s",
            request.spoiler, len(list(request.items)),
            len(raw_messages),
            raw_messages[0].message_id if raw_messages else None,
        )
        messages = [
            DeliveredMessage(
                chat_id=getattr(getattr(m, "chat", None), "id", None) or fallback_chat
                        or request.chat_id,
                message_id=m.message_id,
                kind=MediaKind.coerce(_kind_of_raw_message(m)),
                file_id=_file_id_of(m),
                thumbnail_file_id=_thumbnail_file_id(m),
                file_unique_id=_file_unique_id_of(m),
                raw=m,
                media_group_id=getattr(m, "media_group_id", None),
                reply_to_message_id=getattr(
                    getattr(m, "reply_to_message", None), "message_id", None
                ),
            )
            for m in raw_messages
        ]
        main = next((m for m in messages if m.raw is raw_main), messages[0] if messages else None)
        return DeliveryResult.delivered(messages, main)


def _kind_of_raw_message(message) -> str:
    if getattr(message, "photo", None):
        return "photo"
    for attr in ("video", "animation", "audio", "document"):
        if getattr(message, attr, None):
            return attr
    if getattr(message, "text", None):
        return "text"
    return "document"


def _make_post_recorder(data, *, local, files=None, media_compact=None,
                        doc_compact=None):
    async def _record(command, result, media_count, document_count):
        if local:
            media_list, doc_list = [], []
            ordered_items = sorted(
                command.items,
                key=lambda item: {
                    "visual": 0, "animation": 1,
                    "audio": 2, "document": 3,
                }.get(family_of(item.kind), 9),
            )
            for delivered, item in zip(result.messages, ordered_items):
                fid = delivered.file_id
                if item.kind is MediaKind.DOCUMENT:
                    doc_list.append(f"document:{fid}:{item.filename or 'file'}")
                else:
                    media_list.append(f"{item.kind.value}:{fid}")
        else:
            media_list, doc_list = media_compact or [], doc_compact or []
        await save_published_post(
            command.user_id, result.main_message.message_id, data,
            media_list, doc_list,
            result.channel_message_ids(result.main_message.chat_id),
        )
    return _record


# ---------------------------------------------------------------------------
# Chat-session publish handlers (legacy "kind:file_id" compact format)
# ---------------------------------------------------------------------------
async def handle_media_publish(context, media_list, caption, spoiler_flag):
    """聊天投稿：发布 file_id 媒体到频道。返回 (主消息, 消息ID列表)。"""
    items = _normalize_chat_items(media_list, [])
    try:
        sent, main = await deliver_items_to_chat(
            context.bot, CHANNEL_ID, items, caption=caption, spoiler=spoiler_flag
        )
    except Exception as exc:
        logger.error("发送媒体失败: %s", exc, exc_info=True)
        return (None, [])
    if not sent:
        return (None, [])
    return (main, [m.message_id for m in sent])


async def handle_document_publish(context, doc_list, caption=None,
                                  reply_to_message_id=None):
    """聊天投稿：发布文档到频道。返回主消息对象或 None。"""
    items = _normalize_chat_items([], doc_list)
    try:
        sent, main = await deliver_items_to_chat(
            context.bot, CHANNEL_ID, items, caption=caption,
            reply_to_message_id=reply_to_message_id,
        )
    except Exception as exc:
        logger.error("发送文档失败: %s", exc, exc_info=True)
        return None
    return main


def InputMediaDocumentFactory(file_handle, filename, caption):
    """兼容旧调用：本地文档文件 → InputMediaDocument（attach 模式）。"""
    from telegram import InputMediaDocument, InputFile
    return InputMediaDocument(
        media=InputFile(file_handle, filename=filename,
                        read_file_handle=False, attach=True),
        caption=caption, parse_mode="HTML" if caption else None,
        filename=filename,
    )


async def publish_submission(update: Update, context: CallbackContext) -> int:
    """聊天会话发布/入审核队列 handler（薄层）。"""
    user_id = update.effective_user.id
    # §moderation: chat-origin submissions are explicit human submissions. An
    # operator block stops NEW posts from this user (history is untouched).
    try:
        from telepost.storage.sqlite.moderation import (
            ModerationRepository, user_subject,
        )
        if await ModerationRepository().is_blocked(user_subject(user_id)):
            await update.effective_message.reply_text(
                tr('🚫 你的投稿权限已被限制，如有疑问请联系管理员。')
            )
            return ConversationHandler.END
    except Exception as exc:
        logger.debug("查阅封禁列表失败，按未封禁放行: %s", exc)

    publish_success = False
    is_callback = update.callback_query is not None

    async def _reply_to_user(text: str):
        if is_callback:
            try:
                await update.callback_query.answer()
            except Exception:
                pass
            try:
                await update.callback_query.edit_message_text(text)
            except Exception:
                try:
                    await update.effective_message.reply_text(text)
                except Exception as exc:
                    logger.error("发送结果通知失败: %s", exc)
        else:
            await update.message.reply_text(text)

    try:
        async with get_db() as conn:
            c = await conn.cursor()
            await c.execute("SELECT * FROM submissions WHERE user_id=?", (user_id,))
            data = await c.fetchone()

        if not data:
            await _reply_to_user(tr('❌ 数据异常，请重新发送 /start'))
            return ConversationHandler.END

        if not (data["tags"] or "").strip():
            if is_callback:
                await update.callback_query.answer(tr('请先填写标签'), show_alert=True)
            else:
                await _reply_to_user(tr('⚠️ 发布前必须填写标签'))
            return STATE['PREVIEW']

        media_list, doc_list = [], []
        try:
            if data["image_id"]:
                media_list = json.loads(data["image_id"])
        except (json.JSONDecodeError, TypeError):
            logger.warning("解析媒体数据失败，user_id: %s", user_id)
        try:
            if data["document_id"]:
                doc_list = json.loads(data["document_id"])
        except (json.JSONDecodeError, TypeError):
            logger.warning("解析文档数据失败，user_id: %s", user_id)

        # Chat submissions ARE human-owned: the acting Telegram user is the
        # verified submitter (§identity). Explicit submitter identity goes into
        # the caption; the raw draft-row fallbacks must never be used.
        caption_data = dict(data)
        caption_data["submitter_user_id"] = user_id
        caption_data["submitter_username"] = (
            data["username"]
            if "username" in data.keys() and data["username"]
            else (update.effective_user.username or "")
        )
        caption_data["submitter_display_name"] = " ".join(
            part for part in (
                update.effective_user.first_name,
                update.effective_user.last_name,
            ) if isinstance(part, str) and part
        )
        caption_data["media_types"] = _kinds_from_chat_items(media_list, doc_list)
        # Shared channel caption builder (body + CTA footer) — the same one the
        # API/review/editorial paths use (§submission-entrypoint), so the CTA
        # never diverges per handler.
        from telepost.application.publication import channel_caption
        caption = channel_caption(caption_data)

        if not media_list and not doc_list:
            await _reply_to_user(tr('❌ 未检测到任何上传文件，请重新发送 /start'))
            async with get_db() as conn:
                await conn.execute(
                    "DELETE FROM submissions WHERE user_id=?", (user_id,)
                )
            return ConversationHandler.END

        spoiler_value = (
            data["spoiler"] if "spoiler" in data.keys() and data["spoiler"] else "false"
        )
        spoiler_flag = spoiler_value.lower() == "true"

        if chat_disposition() == SubmissionDisposition.REVIEW_REQUIRED:
            from handlers.review import queue_review_from_file_ids

            review_media, review_documents = _review_items(media_list, doc_list)
            username = (
                data["username"]
                if "username" in data.keys() and data["username"]
                else (update.effective_user.username or "")
            )
            anonymous_value = (
                data["anonymous"]
                if "anonymous" in data.keys() and data["anonymous"]
                else "false"
            )
            review_result = await queue_review_from_file_ids(
                context.bot,
                review_media,
                review_documents,
                tags=data["tags"] or "",
                title=data["title"] or "",
                note=data["note"] or "",
                link=data["link"] or "",
                anonymous=str(anonymous_value).lower() == "true",
                spoiler=spoiler_flag,
                user_id=user_id,
                username=username,
                idempotency_key=f"submission:{data['timestamp']}",
                source="chat",
                # Chat submissions are explicit human submissions: the acting
                # Telegram user IS the verified submitter (§identity).
                submitter_user_id=user_id,
                submitter_username=username,
                submitter_display_name=caption_data["submitter_display_name"],
                actor_kind="user",
                actor_subject=f"telegram:{user_id}",
            )
            from ui.messages import MessageFormatter
            await _reply_to_user(
                MessageFormatter.publication_result(
                    review=True, review_id=review_result['review_id']
                )
            )
            publish_success = True
            return ConversationHandler.END

        # Direct publish branch (DIRECT_PUBLISH disposition): an optional novel
        # preview enrichment MAY add a Telegraph "read online" link before the
        # channel post is formed. It never runs for REVIEW_REQUIRED (the
        # preview binds to a REAL publication, not to a review card), never
        # postpones/alters the TXT document, and never fails the publication.
        preview_url = ""
        novel_preview = _build_novel_preview(context.bot)
        if novel_preview is not None:
            try:
                final_items = _items_from_dicts(
                    _normalize_chat_items(media_list, doc_list)
                )
                preview = await novel_preview.enrich(
                    publication_key=f"submission:{data['timestamp']}",
                    title=caption_data.get("title") or "",
                    items=final_items,
                    fetch=_make_txt_fetch(context.bot),
                )
                if preview.succeeded:
                    preview_url = preview.url
            except Exception as exc:
                logger.warning("chat novel preview skipped: %s", type(exc).__name__)
        if preview_url:
            caption = channel_caption({**caption_data, "novel_preview_url": preview_url})

        chat_items = _normalize_chat_items(media_list, doc_list)
        # A novel with a Telegraph preview page keeps the root caption on the
        # single file and attaches a [ 📖 在线阅读 ] root inline button via
        # root_navigation (no bare-link message, no Instant View). _chat_delivery_with_readonline
        # rebuilds the caption with include_readonline_footer=False so the
        # channel root shows the button exactly once (§online-reading).
        chat_items, deliver_caption, root_navigation = _chat_delivery_with_readonline(
            chat_items, caption, preview_url, caption_data=caption_data,
        )
        sent_message = None
        all_message_ids = []
        if chat_items:
            try:
                sent_messages, sent_message = await deliver_items_to_chat(
                    context.bot, CHANNEL_ID, chat_items,
                    caption=deliver_caption, spoiler=spoiler_flag,
                    root_navigation=root_navigation,
                )
                all_message_ids = _channel_message_ids(sent_messages, sent_message)
            except Exception as exc:
                logger.error("发布到频道失败: %s", exc, exc_info=True)
                sent_message, all_message_ids = None, []

        if not sent_message:
            await _reply_to_user(
                tr("""❌ 内容发送失败。
您的投稿数据已保留，请稍后重新发送 /submit 并完成相同步骤，或联系管理员处理。""")
            )
            return ConversationHandler.END

        if str(CHANNEL_ID).startswith('@'):
            channel_username = str(CHANNEL_ID).lstrip('@')
            submission_link = (
                f"https://t.me/{channel_username}/{sent_message.message_id}"
            )
        else:
            submission_link = tr('频道无公开链接')

        await _reply_to_user(
            tr("""🎉 投稿已成功发布到频道！

🔗 查看发布内容：
{p0}

感谢你的投稿，欢迎再次光临～""").format(p0=submission_link)
        )
        publish_success = True

        await save_published_post(
            user_id, sent_message.message_id, {**dict(data), "direct_submitter_user_id": user_id},
            media_list, doc_list, all_message_ids,
        )

        # UNIFIED publication-success hook (§notify-submitter): the trigger is
        # the CONFIRMED channel publish. DIRECT_PUBLISH chat submissions are
        # human-owned (submitter == the acting Telegram user) and are notified
        # exactly as reviewed/editorial publishes — never before success.
        try:
            from telepost.application.submitter_notify import (
                ManagerAcceptanceContext,
                ManagerNotifyService,
                PublicationContext,
                SubmitterNotifyService,
                lookup_preview_url,
            )
            anonymous_flag = (
                (data["anonymous"] if "anonymous" in data.keys() else "false")
            ) == "true"
            context = PublicationContext(
                source="chat_direct",
                publication_id=int(sent_message.message_id),
                submitter_user_id=int(user_id),
                submitter_username=str(update.effective_user.username or ""),
                anonymous=anonymous_flag,
                link=submission_link,
                preview_url=(
                    await lookup_preview_url(f"submission:{data['timestamp']}")
                    if "timestamp" in data.keys()
                    else ""
                ),
            )
            await SubmitterNotifyService().notify_published(context)
            await ManagerNotifyService().notify_accepted(
                ManagerAcceptanceContext(
                    logical_submission_id=f"publication:{int(sent_message.message_id)}",
                    publication_id=int(sent_message.message_id),
                    submitter_user_id=int(user_id),
                    submitter_username=str(update.effective_user.username or ""),
                    submitter_display_name=caption_data["submitter_display_name"],
                    anonymous=anonymous_flag,
                    link=submission_link,
                    source="chat_direct",
                    status="published",
                    actor_kind="user",
                    actor_subject=f"user:{int(user_id)}",
                )
            )
        except Exception:
            logger.debug("Chat 直发人类通知入队失败: user_id=%s", user_id)

    except Exception as exc:
        logger.error("发布投稿失败: %s", exc, exc_info=True)
        try:
            await _reply_to_user(tr('❌ 发布失败，您的投稿数据已保留，请稍后重试或联系管理员。'))
        except Exception as notify_err:
            logger.error("发送失败通知时出错: %s", notify_err)
    finally:
        if not publish_success:
            logger.warning("用户 %s 投稿未完成，会话数据已保留待恢复或超时清理", user_id)
        else:
            try:
                async with get_db() as conn:
                    await conn.execute(
                        "DELETE FROM submissions WHERE user_id=?", (user_id,)
                    )
            except Exception as exc:
                logger.error("删除数据错误: %s", exc)
        try:
            await cleanup_old_data()
        except Exception as exc:
            logger.error("清理过期数据失败: %s", exc)

    return ConversationHandler.END
