"""Telegram adapter that stages review previews in the private review chat.

Uploads incoming local files / file_ids as ordered albums+singles, applies
flood-control pacing/backoff, and returns the now-hosted Telegram ``file_id``
values. Implements :class:`telepost.application.review_queue.StagingPort`.

PTB lives here and in ``sender.py`` only; the application service never sees it.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import List, Optional, Tuple

from telegram import (
    InputFile,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
)
from telegram.error import BadRequest, NetworkError, RetryAfter

from ..application.review_queue import work_id_from_link
from .delivery.executor import is_remote_fetch_error
from .delivery.preparation import (
    PHOTO_MAX_BYTES,
    cleanup_prepared_dicts,
    is_photo_constraint_error,
    reclassify_oversized_dicts as reclassify_oversized,
    retry_photo_derivative,
)
from .delivery.sender import file_id_of, timeout_kwargs
from . import review_keyboard

logger = logging.getLogger(__name__)


def _thumbnail_file_id(message) -> str:
    for attr in ("video", "animation", "document", "audio"):
        value = getattr(message, attr, None)
        thumbnail = getattr(value, "thumbnail", None) or getattr(value, "thumb", None)
        if thumbnail and getattr(thumbnail, "file_id", ""):
            return thumbnail.file_id
    return ""


def _review_message_ids(row) -> List[int]:
    import json
    try:
        ids = [int(v) for v in json.loads(row["review_message_ids"] or "[]")]
    except (TypeError, ValueError, json.JSONDecodeError):
        ids = []
    control = row["control_message_id"]
    if control:
        ids.append(int(control))
    return list(dict.fromkeys(ids))


def _retry_after_seconds(exc: RetryAfter) -> float:
    value = getattr(exc, "retry_after", 5) or 5
    if hasattr(value, "total_seconds"):
        value = value.total_seconds()
    try:
        return max(float(value), 0.0)
    except (TypeError, ValueError):
        return 5.0


def _is_remote_item(item: dict) -> bool:
    """True for an item sent by URL (a novel's cover) instead of a local file."""
    return bool(item.get("url")) and not item.get("path")


def _remote_cover_item(cover_url: Optional[str]) -> list:
    """Review-group preview item for a novel's REAL cover (§novel-cover).

    The canonical cover is an asset-only ``:novelcover`` reference that PixivFlow
    never materializes locally, so there is no file and no Telegram ``file_id``
    to stage: it is sent by URL exactly like the channel publication does.
    ``staging_only`` keeps it out of the recorded media — the publication builds
    its cover from the canonical asset and must never count it twice.
    """
    url = str(cover_url or "").strip()
    if not url:
        return []
    return [{
        "kind": "photo", "type": "photo", "url": url,
        "staging_only": True, "presentation_only": True,
    }]


class TelegramReviewStager:
    def __init__(self, bot, review_chat_id, *,
                 album_size: int = 10,
                 preview_interval: float = 0.75,
                 preview_timeout: float = 120.0,
                 preview_max_attempts: int = 5,
                 thread: bool = True,
                 sleep: Callable[[float], Awaitable] = asyncio.sleep,
                 photo_max_bytes: int = PHOTO_MAX_BYTES,
                 chat_id_getter: Optional[Callable[[], object]] = None):
        self._bot = bot
        self._chat_id = review_chat_id
        self._chat_id_getter = chat_id_getter
        self._album_size = album_size
        self._interval = preview_interval
        self._max_attempts = preview_max_attempts
        self._thread = thread
        self._sleep = sleep
        self._photo_max_bytes = photo_max_bytes
        self._preview_timeout = preview_timeout
        self._timeouts = timeout_kwargs(preview_timeout)
        # Monotonic deadline of the CURRENT staging call, or None when the
        # caller does not require bounded staging (background repair / tests).
        self._staging_deadline: Optional[float] = None
        # Per-staging-call observability (P0): retry timeline fed into the
        # review failure audit. Reset on every ``_stage`` entry.
        self.last_staging_stats: dict = {}

    # ---- StagingPort ---------------------------------------------------
    async def stage_local(self, files, *, caption: str, spoiler: bool,
                          message_ids: Optional[List[int]] = None,
                          cover_url: Optional[str] = None,
                          specs: Optional[list] = None
                          ) -> Tuple[list, list, List[int], list]:
        ids: List[int] = message_ids if message_ids is not None else []
        prepared, decisions = reclassify_oversized(
            list(files), max_bytes=self._photo_max_bytes, use_preview=True
        )
        # The cover preview leads the submission so the caption lands on it and
        # the review group sees the same shape as the channel (§novel-cover):
        # visual root first, TXT document reply after.
        staged_items = list(_remote_cover_item(cover_url))
        # §original-preservation: a review ships documentary originals only
        # when at least one image could not be delivered as a plain within-
        # limits photo (it had to be compressed, previewed or downgraded to a
        # document). When EVERY image passes through untouched, no original
        # document is needed. When ANY image is transformed, the whole album
        # keeps every original as a document so the review card stays a
        # consistent "N 张照片 + M 份原图" instead of an uneven mix.
        photo_indexes = [
            index for index, item in enumerate(prepared)
            if item.get("kind") in {"photo", "image"}
        ]
        needs_originals = any(
            prepared[index].get("preparation_reason") not in (None, "pass_through")
            for index in photo_indexes
        )
        original_documents = []
        for index, item in enumerate(prepared):
            staged_items.append(item)
            if not needs_originals or item.get("kind") not in {"photo", "image"}:
                continue
            original_path = item.get("original_path") or item.get("path")
            if not original_path:
                continue
            original_documents.append({
                "kind": "document",
                "path": original_path,
                "filename": files[index].get("filename")
                or item.get("filename") or "image",
                "original": True,
            })
        staged_items.extend(original_documents)
        try:
            media, documents = await self._stage(
                staged_items, caption, spoiler, ids, local=True, specs=specs
            )
            return media, documents, ids, decisions
        finally:
            cleanup_prepared_dicts(prepared)

    async def stage_file_ids(self, media, documents, *, caption: str, spoiler: bool,
                             message_ids: Optional[List[int]] = None,
                             cover_url: Optional[str] = None,
                             specs: Optional[list] = None
                             ) -> Tuple[list, list, List[int]]:
        items = list(_remote_cover_item(cover_url)) + [
            {"kind": item["type"], "type": item["type"], "file_id": item["file_id"]}
            for item in media
        ] + [
            {"kind": "document", "type": "document", "file_id": item["file_id"],
             "filename": item.get("filename") or "file",
             **({"original": True} if item.get("original") else {})}
            for item in documents
        ]
        ids: List[int] = message_ids if message_ids is not None else []
        staged_media, staged_documents = await self._stage(
            items, caption, spoiler, ids, local=False, specs=specs
        )
        return staged_media, staged_documents, ids

    @property
    def chat_id(self):
        # Late lookup of the module global so monkeypatched review-chat ids
        # (tests / runtime config) are always current.
        return self._chat_id_getter() if self._chat_id_getter else self._chat_id

    async def delete_preview_messages(self, message_ids: List[int]) -> None:
        for message_id in message_ids or []:
            try:
                await self._bot.delete_message(
                    chat_id=self.chat_id, message_id=message_id
                )
            except Exception:
                logger.debug("清理审核群预览消息失败: %s", message_id, exc_info=True)

    async def cleanup_files(self, files) -> None:
        directories = set()
        for item in files or []:
            for path in (item.get("path"), item.get("preview_path")):
                if not path:
                    continue
                directories.add(os.path.dirname(path))
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("删除 API 临时文件失败: %s", path, exc_info=True)
        for directory in directories:
            try:
                os.rmdir(directory)
            except OSError:
                pass

    async def notify_reused(self, row) -> None:
        text = review_keyboard.reused_notice_text(row)
        kwargs = {
            "chat_id": self.chat_id, "text": text,
            "disable_web_page_preview": True, **self._timeouts_now(),
        }
        message_ids = _review_message_ids(row)
        if str(row["review_chat_id"]) == str(self.chat_id) and message_ids:
            kwargs.update(
                reply_to_message_id=message_ids[-1],
                allow_sending_without_reply=True,
            )
        await self._send_throttled(lambda: self._bot.send_message(**kwargs))
        logger.info("重复投稿已在审核群提示: review_id=%s status=%s",
                    row["id"], row["status"])

    async def notify_superseded(self, *, source_review_id: int,
                                old_message_ids, new_review_id: int) -> None:
        """Make the replaced generation's review card non-actionable.

        The replacement is already committed, so this is presentation only: the
        old control message is rewritten as history and its inline keyboard is
        removed. A failure here never invalidates the replacement — every
        moderation path re-checks the chain head server-side (§refetch)."""
        message_ids = [int(m) for m in (old_message_ids or []) if m]
        if not message_ids:
            return
        from telegram import InlineKeyboardMarkup

        text = review_keyboard.superseded_notice_text(
            new_review_id=int(new_review_id),
            source_review_id=int(source_review_id or 0),
        )
        # Superseded ⇒ ALL moderation actions removed, and — §submission-
        # entrypoint — the old review card never carries a PUBLIC submission
        # acquisition CTA (public CTAs belong only to final Channel Publications).
        reply_markup = InlineKeyboardMarkup([])
        control_id = message_ids[-1]
        try:
            await self._bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=control_id,
                text=text,
                reply_markup=reply_markup,
                disable_web_page_preview=True,
                **self._timeouts_now(),
            )
        except Exception:
            logger.warning("替换后更新旧审核卡失败（后端 stale guard 仍生效）: "
                           "review_id=%s message=%s", source_review_id, control_id,
                           exc_info=True)
            return
        logger.info("被替代审核卡已失效: review_id=%s → 新审核 #%s",
                    source_review_id, new_review_id)

    async def send_control_message_id(self, *, review_id, command,
                                      preview_message_ids,
                                      media_count: int = 0,
                                      document_count: int = 0,
                                      original_count: int = 0) -> int:
        text = review_keyboard.control_text(
            review_id=review_id, command=command,
            media_count=media_count, document_count=document_count,
            original_count=original_count,
        )
        reply_to = (
            preview_message_ids[-1]
            if self._thread and preview_message_ids else None
        )
        message = await self._send_throttled(lambda: self._bot.send_message(
            chat_id=self.chat_id,
            text=text,
            reply_to_message_id=reply_to,
            reply_markup=review_keyboard.review_keyboard(
                review_id,
                command.link,
                spoiler=bool(command.spoiler),
                source=command.source,
                work_id=(command.work_id
                         or work_id_from_link(command.link or "")),
                submitter_user_id=command.submitter_user_id,
                actor_kind=command.actor_kind,
                actor_subject=command.actor_subject,
            ),
            disable_web_page_preview=True,
            **self._timeouts_now(),
        ))
        return message.message_id

    # ---- staging budget -------------------------------------------------
    def set_staging_deadline(self, deadline: Optional[float]) -> None:
        """Bound how long the CURRENT staging call may take (monotonic clock).

        Submissions are staged inline inside the HTTP request, while the routing
        layer answers 502 for anything slower than its own timeout
        (``ROUTER_TIMEOUT_SECONDS``). Unbounded retries therefore handed callers
        a synthetic 502 for a submission that was still running, which makes
        "not processed" and "processed and failed" indistinguishable. Every
        remaining Telegram call is capped to the remaining budget here, so the
        request always answers by itself before the router gives up.
        """
        self._staging_deadline = deadline

    def _budget_left(self) -> Optional[float]:
        if self._staging_deadline is None:
            return None
        return self._staging_deadline - time.monotonic()

    def _timeouts_now(self) -> dict:
        left = self._budget_left()
        if left is None or left >= self._preview_timeout:
            return self._timeouts
        return timeout_kwargs(max(left, 1.0))

    def _require_budget(self) -> None:
        left = self._budget_left()
        if left is not None and left <= 0:
            raise RuntimeError(
                "审核预览暂存超时（submission staging timeout），本次投稿未完成"
            )

    # ---- throttle ------------------------------------------------------
    async def _send_throttled(self, factory: Callable[[], Awaitable]):
        last_error = None
        for attempt in range(self._max_attempts):
            self._require_budget()
            try:
                return await factory()
            except RetryAfter as exc:
                last_error = exc
                # Telegram's retry_after is a MINIMUM wait (Bot API
                # ResponseParameters). Pay it in full: never truncate it
                # (the old 60s cap re-sent while the flood limit was still
                # in force) and never amplify it (each 429 carries its own
                # authoritative value). The +1s margin absorbs timer jitter
                # (asyncio timers may wake early on Windows).
                wait = _retry_after_seconds(exc) + 1.0
                self._record_retry(attempt, _retry_after_seconds(exc), wait)
                logger.warning(
                    "审核预览触发 Telegram 限流，等待 %.1fs 后重试（第 %d/%d 次）",
                    wait, attempt + 1, self._max_attempts,
                )
            except Exception as exc:
                msg = str(exc).lower()
                if not any(k in msg for k in ("flood", "retry after", "too many")):
                    raise
                last_error = exc
                wait = 5.0
                self._record_retry(attempt, None, wait)
            if attempt + 1 >= self._max_attempts:
                raise last_error
            left = self._budget_left()
            if left is not None and wait >= left:
                # The demanded wait cannot fit in the remaining staging
                # budget. Stop now instead of sleeping out the clock: after a
                # capped sleep, timer jitter could start the next attempt
                # against an unpaid retry_after (an early re-send), and the
                # request must answer within its own budget anyway.
                raise RuntimeError(
                    "审核预览暂存超时（submission staging timeout），本次投稿未完成"
                )
            await self._sleep(wait)
        raise RuntimeError("审核预览重试次数已耗尽")

    def _record_retry(self, attempt: int, retry_after: Optional[float],
                      wait: float) -> None:
        """P0 observability: every throttled retry stays inspectable.

        ``last_staging_stats`` is reset per staging call (see ``_stage``) and
        feeds the ``review.failed`` audit detail, so a staging timeout can be
        explained from durable evidence (retry_after vs. remaining budget)
        instead of guesswork.
        """
        entry = {
            "attempt": attempt + 1,
            "retry_after": retry_after,
            "wait": wait,
            "budget_left": self._budget_left(),
        }
        stats = self.last_staging_stats.get("retries")
        if stats is None:
            self.last_staging_stats["retries"] = [entry]
        else:
            stats.append(entry)

    # ---- media construction -------------------------------------------
    def _make_media_item(self, kind, media, *, caption, spoiler, filename=None):
        parse_mode = "HTML" if caption else None
        if kind == "photo":
            return InputMediaPhoto(media=media, caption=caption,
                                  parse_mode=parse_mode, has_spoiler=spoiler)
        if kind == "video":
            return InputMediaVideo(media=media, caption=caption,
                                  parse_mode=parse_mode, has_spoiler=spoiler)
        if kind == "audio":
            return InputMediaAudio(media=media, caption=caption,
                                   parse_mode=parse_mode)
        if filename:
            return InputMediaDocument(media=media, filename=filename,
                                      caption=caption, parse_mode=parse_mode)
        return InputMediaDocument(media=media, caption=caption,
                                  parse_mode=parse_mode)

    def _family(self, kind) -> Optional[str]:
        if kind in {"photo", "video"}:
            return "visual"
        if kind in {"audio", "document"}:
            return kind
        return None

    # ---- senders -------------------------------------------------------
    async def _local_album(self, chunk, caption, spoiler, reply_to):
        async def factory():
            # Handles MUST stay open until the awaited send finishes (PTB reads
            # them during serialization). Closing them in a finally before the
            # caller finishes awaiting produced "can't be used in await" races.
            handles = [open(item["path"], "rb") for item in chunk]
            group = []
            try:
                for index, item in enumerate(chunk):
                    media = InputFile(
                        handles[index], filename=item["filename"],
                        read_file_handle=False, attach=True,
                    )
                    group.append(self._make_media_item(
                        item["kind"], media,
                        caption=caption if index == 0 else None,
                        spoiler=spoiler, filename=item["filename"],
                    ))
                kwargs = dict(chat_id=self.chat_id, media=group, **self._timeouts_now())
                if reply_to is not None:
                    kwargs["reply_to_message_id"] = reply_to
                return await self._bot.send_media_group(**kwargs)
            finally:
                for handle in handles:
                    try:
                        handle.close()
                    except Exception:
                        logger.debug("关闭预览文件句柄失败", exc_info=True)
        return await self._send_throttled(factory)

    def _photo_send(self, path, filename, caption, spoiler, common):
        async def factory():
            handle = open(path, "rb")
            try:
                media = InputFile(handle, filename=filename,
                                  read_file_handle=False, attach=True)
                return await self._bot.send_photo(
                    photo=media, caption=caption,
                    parse_mode="HTML" if caption else None,
                    has_spoiler=spoiler, **common)
            finally:
                handle.close()
        return factory

    def _document_send(self, path, filename, caption, common):
        async def factory():
            handle = open(path, "rb")
            try:
                media = InputFile(handle, filename=filename,
                                  read_file_handle=False, attach=True)
                return await self._bot.send_document(
                    document=media, filename=filename, caption=caption,
                    parse_mode="HTML" if caption else None, **common)
            finally:
                handle.close()
        return factory

    async def _local_photo_single(self, item, caption, spoiler, reply_to):
        """Send one local photo; Telegram's verdict, not ours, is the last word.

        On a photo-constraint rejection (dimensions / ratio / size) the artifact
        gets exactly ONE bounded re-process and is retried as a photo; only if
        that also fails does it go out as a document.
        """
        common = {"chat_id": self.chat_id, **self._timeouts_now()}
        if reply_to is not None:
            common["reply_to_message_id"] = reply_to
        path = item["path"]
        filename = item.get("filename") or "file"
        try:
            return await self._send_throttled(
                self._photo_send(path, filename, caption, spoiler, common)
            )
        except Exception as exc:
            if not is_photo_constraint_error(exc):
                raise
            logger.warning(
                "审核预览照片被 Telegram 拒绝（%s），执行一次上限内的重新压缩: %s",
                exc, filename,
            )

        derivative = retry_photo_derivative(path, max_bytes=self._photo_max_bytes)
        if derivative:
            try:
                return await self._send_throttled(
                    self._photo_send(
                        derivative, f"{os.path.splitext(filename)[0]}.jpg",
                        caption, spoiler, common,
                    )
                )
            except Exception as retry_exc:
                if not is_photo_constraint_error(retry_exc):
                    raise
                logger.warning(
                    "审核预览照片二次压缩后仍被拒绝（%s），改按文档发送: %s",
                    retry_exc, filename,
                )
            finally:
                try:
                    os.remove(derivative)
                except OSError:
                    pass

        # No bounded photo attempt is left: a document is the only legal target.
        # ``_stage`` reads item["kind"] after the send, so this item is staged
        # (and later published) as a document too.
        item["kind"] = "document"
        item["preparation_reason"] = "photo_constraint_document_fallback"
        return await self._send_throttled(
            self._document_send(path, filename, caption, common)
        )

    async def _local_single(self, item, caption, spoiler, reply_to):
        common = {"chat_id": self.chat_id, **self._timeouts_now()}
        if reply_to is not None:
            common["reply_to_message_id"] = reply_to
        kind = item["kind"]

        if kind == "photo" and item.get("path"):
            return await self._local_photo_single(item, caption, spoiler, reply_to)

        async def factory():
            # A remote item (a novel's cover) has no local file: Telegram fetches
            # the URL itself, exactly like the channel publication. Every other
            # item is a local file whose handle must stay open until the awaited
            # send finishes.
            handle = open(item["path"], "rb") if item.get("path") else None
            media = (
                InputFile(handle, filename=item["filename"],
                          read_file_handle=False, attach=True)
                if handle is not None else item["url"]
            )
            try:
                if kind == "photo":
                    return await self._bot.send_photo(
                        photo=media, caption=caption,
                        parse_mode="HTML" if caption else None,
                        has_spoiler=spoiler, **common)
                if kind == "video":
                    return await self._bot.send_video(
                        video=media, caption=caption,
                        parse_mode="HTML" if caption else None,
                        has_spoiler=spoiler, **common)
                if kind == "animation":
                    return await self._bot.send_animation(
                        animation=media, caption=caption,
                        parse_mode="HTML" if caption else None,
                        has_spoiler=spoiler, **common)
                if kind == "audio":
                    return await self._bot.send_audio(
                        audio=media, caption=caption,
                        parse_mode="HTML" if caption else None, **common)
                return await self._bot.send_document(
                    document=media, filename=item.get("filename"),
                    caption=caption, parse_mode="HTML" if caption else None,
                    **common)
            finally:
                if handle is not None:
                    handle.close()
        return await self._send_throttled(factory)

    async def _file_id_album(self, chunk, caption, spoiler, reply_to):
        group = [
            self._make_media_item(
                item["kind"], item["file_id"],
                caption=caption if index == 0 else None,
                spoiler=spoiler, filename=item.get("filename"),
            )
            for index, item in enumerate(chunk)
        ]
        kwargs = dict(chat_id=self.chat_id, media=group, **self._timeouts_now())
        if reply_to is not None:
            kwargs["reply_to_message_id"] = reply_to
        return await self._send_throttled(
            lambda: self._bot.send_media_group(**kwargs)
        )

    async def _file_id_single(self, item, caption, spoiler, reply_to):
        common = {"chat_id": self.chat_id, **self._timeouts_now()}
        if reply_to is not None:
            common["reply_to_message_id"] = reply_to
        kind = item["kind"]
        parse = "HTML" if caption else None
        kw = dict(caption=caption, parse_mode=parse, **common)
        # URL-sent items (a novel's cover) carry no file_id yet.
        media_ref = item.get("file_id") or item.get("url")

        if kind == "photo":
            return await self._send_throttled(
                lambda: self._bot.send_photo(
                    photo=media_ref, has_spoiler=spoiler, **kw)
            )
        if kind == "video":
            return await self._send_throttled(
                lambda: self._bot.send_video(
                    video=media_ref, has_spoiler=spoiler, **kw)
            )
        if kind == "animation":
            return await self._send_throttled(
                lambda: self._bot.send_animation(
                    animation=media_ref, has_spoiler=spoiler, **kw)
            )
        if kind == "audio":
            return await self._send_throttled(
                lambda: self._bot.send_audio(audio=media_ref, **kw)
            )
        return await self._send_throttled(
            lambda: self._bot.send_document(
                document=media_ref, filename=item.get("filename"), **kw)
        )

    # ---- core staging --------------------------------------------------
    async def _stage(self, items, caption, spoiler, message_ids, *, local,
                     specs=None):
        # ``specs`` (optional out-list) is kept parallel to ``message_ids``:
        # exactly one ``{kind, file_id}`` entry per appended message id, in the
        # same order. It lets the caller re-edit each already-sent preview
        # message (e.g. to flip the spoiler mask on demand).
        self.last_staging_stats = {
            "started": time.monotonic(),
            "deadline": self._staging_deadline,
            "retries": [],
        }
        runs: List[tuple] = []
        for item in items:
            kind = item["kind"] if local else item["type"]
            family = self._family(kind)
            # A remote item is always sent alone: Telegram accepts a URL as an
            # album member, but a cover must never be bundled with the pieces it
            # introduces, and nothing may join the run after it.
            joinable = (
                family is not None
                and runs
                and runs[-1][0] == family
                and not _is_remote_item(item)
                and not _is_remote_item(runs[-1][1][-1])
                and len(runs[-1][1]) < self._album_size
            )
            if joinable:
                runs[-1][1].append(item)
            else:
                runs.append((family, [item]))

        staged_media: list = []
        staged_documents: list = []
        last_message_id = None
        album_index = 0

        for run_index, (family, chunk) in enumerate(runs):
            reply_to = (
                last_message_id
                if (self._thread and last_message_id is not None) else None
            )
            is_album = family is not None and len(chunk) > 1
            chunk_caption = caption if album_index == 0 else None
            messages = None

            if is_album:
                if album_index > 0 and self._interval > 0:
                    await self._sleep(self._interval)
                try:
                    messages = await (
                        self._local_album(chunk, chunk_caption, spoiler, reply_to)
                        if local else
                        self._file_id_album(chunk, chunk_caption, spoiler, reply_to)
                    )
                except Exception as exc:
                    # A 413 explicitly rejects the request. Keep smaller albums
                    # in source order rather than degrading the entire gallery
                    # to singles. Process each part through this loop so sent
                    # IDs remain available for cleanup if a later part fails.
                    error_text = str(exc).lower()
                    if (
                        "request entity too large" in error_text
                        or "payload too large" in error_text
                        or getattr(exc, "status_code", None) == 413
                    ):
                        midpoint = len(chunk) // 2
                        runs[run_index + 1:run_index + 1] = [
                            (family, chunk[:midpoint]),
                            (family, chunk[midpoint:]),
                        ]
                        logger.warning(
                            "审核相册上传体积过大，将 %d 个文件拆为 %d + %d",
                            len(chunk), midpoint, len(chunk) - midpoint,
                        )
                        continue
                    # TimedOut / network errors must never degrade to singles:
                    # Telegram may have accepted the album before the response
                    # was lost, and resending would duplicate it. RetryAfter is
                    # already handled (with backoff) inside _send_throttled.
                    if isinstance(exc, NetworkError) and not isinstance(exc, BadRequest):
                        raise
                    logger.warning(
                        "审核相册发送失败（%s），降级为逐张发送 %d 个文件",
                        exc, len(chunk),
                    )
                    messages = None

            if is_album and messages is not None and len(messages) != len(chunk):
                for message in messages:
                    message_ids.append(message.message_id)
                raise RuntimeError(
                    f"返回消息数 {len(messages)} 与文件数 {len(chunk)} 不一致"
                )

            if messages is None:
                messages = []
                for within, item in enumerate(chunk):
                    if is_album:
                        if within > 0 and self._interval > 0:
                            await self._sleep(self._interval)
                    item_reply = reply_to if within == 0 else (
                        last_message_id
                        if (self._thread and last_message_id is not None) else None
                    )
                    single_caption = chunk_caption if within == 0 else None
                    try:
                        single = await (
                            self._local_single(item, single_caption, spoiler, item_reply)
                            if local else
                            self._file_id_single(item, single_caption, spoiler, item_reply)
                        )
                    except BadRequest as exc:
                        # An explicitly rejected URL cover is presentation only.
                        # Keep the caption and send the actual draft for review.
                        # Never suppress ambiguous network errors or a sole item.
                        if (
                            not is_album
                            and _is_remote_item(item)
                            and item.get("staging_only")
                            and item.get("presentation_only")
                            and any(
                                not later.get("staging_only")
                                for _, following in runs[run_index + 1:]
                                for later in following
                            )
                            and is_remote_fetch_error(exc)
                        ):
                            logger.warning("optional review cover skipped after Telegram URL fetch rejection")
                            continue
                        raise
                    messages.append(single)
                    message_ids.append(single.message_id)
                    last_message_id = single.message_id
            else:
                for message in messages:
                    message_ids.append(message.message_id)
                last_message_id = messages[-1].message_id

            if not messages:
                continue  # the next real preview still owns the initial caption
            for message, item in zip(messages, chunk):
                fid = file_id_of(message)
                if not fid:
                    raise RuntimeError("审核群预览未返回 Telegram file_id")
                item_kind = item["kind"] if local else item["type"]
                if specs is not None:
                    specs.append({
                        "kind": item_kind,
                        "file_id": fid,
                        "staging_only": bool(item.get("staging_only")),
                        "presentation_only": bool(item.get("presentation_only")),
                    })
                if item.get("staging_only"):
                    continue
                if item_kind == "document":
                    staged = {
                        "file_id": fid,
                        "filename": item.get("filename") or "file",
                    }
                    if item.get("original"):
                        staged["original"] = True
                    staged_documents.append(staged)
                else:
                    staged = {"type": item_kind, "file_id": fid}
                    thumb = _thumbnail_file_id(message)
                    if thumb:
                        staged["thumbnail_file_id"] = thumb
                    staged_media.append(staged)

            album_index += 1

        return staged_media, staged_documents
