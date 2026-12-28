"""Batch execution orchestration, independent of PTB.

Given a :class:`DeliveryPlan` and a :class:`Sender`, walks the batches, applies
the chain/post reply topology, puts the caption on the very first message only
and distinguishes three outcomes:

* confirmed success                 → ``DeliveryResult.delivered``;
* certain failure                   → ``DeliveryResult.failed``; the caller sees
                                       every message that already landed;
* network uncertainty during an     → ``DeliveryResult.uncertain`` – Telegram
  album / single send                 might have accepted it, so the caller must
                                       NEVER blindly resend it.

A rejected album stops the batch. Splitting it into single sends would silently
change the publication layout; confirmed earlier batches remain checkpointed.
"""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import os
import tempfile
import urllib.request
from urllib.parse import urlparse
from typing import Callable, List, Optional, Protocol

from ...domain.delivery import (
    DeliveredMessage,
    DeliveryResult,
    LocalFile,
    MediaItem,
    MediaKind,
    RemoteUrl,
    ReplyMode,
)
from ...observability.redact import redact_text
from .planner import Batch, DeliveryPlan
from .preparation import (
    PHOTO_MAX_BYTES,
    is_photo_constraint_error,
    retry_photo_derivative,
)

logger = logging.getLogger(__name__)

#: Telegram's own URL fetcher failed to download a remote media source.
REMOTE_FETCH_ERROR_MARKERS = (
    "webpage_curl_failed",
    "failed to fetch",
    "failed to get http url content",
    "failed to download",
    "source url",
    "url_fetch",
)


class NetworkFailure(Exception):
    """A Telegram response was lost (timeout/network) after the request was sent.

    Resending after this can duplicate an album Telegram actually received.
    ``original`` preserves the transport exception (e.g. PTB TimedOut) so the
    outer facade can re-raise the same type to callers.
    """

    def __init__(self, *args, original: Optional[BaseException] = None):
        super().__init__(*args)
        self.original = original


class Sender(Protocol):
    """PTB-side transport. The gateway implements this."""

    async def send_album(
        self, batch: Batch, *, reply_to: Optional[int], caption: Optional[str]
    ) -> List[DeliveredMessage]: ...

    async def send_single(
        self, item, *, reply_to: Optional[int], caption: Optional[str]
    ) -> DeliveredMessage: ...


OnSent = Callable[[List[DeliveredMessage]], None]


def is_remote_fetch_error(error: object) -> bool:
    """True when Telegram itself could not fetch an external media URL."""
    text = str(error or "").lower()
    return any(marker in text for marker in REMOTE_FETCH_ERROR_MARKERS)


def _download_remote(url: str, max_bytes: int = PHOTO_MAX_BYTES) -> str:
    """Stream one remote media source to a bounded temp file.

    Runs in a worker thread (blocking urllib I/O); Telegram's User-Agent is
    deliberately reused so proxy/CDN policy treats TelePost like Telegram.

    Pixiv CDN (``i.pximg.net``) additionally rejects requests without a pixiv
    Referer. The media proxy normally supplies it, but this local fallback
    adds it directly so a proxy outage cannot fail the whole channel publish
    with HTTP 403 (see test coverage in tests/test_remote_fetch_fallback.py).
    """
    headers = {"User-Agent": "TelegramBot-LinkPreview/0.1"}
    try:
        host = urlparse(url).hostname
    except ValueError:
        host = None
    if host and host.endswith("i.pximg.net"):
        headers["Referer"] = "https://www.pixiv.net/"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=60) as response:
        content_type = (response.headers.get("content-type") or "").split(";")[0].strip()
        if content_type and not content_type.startswith(
            ("image/", "video/", "audio/", "application/")
        ):
            raise ValueError(f"remote media has unsupported type {content_type!r}: {url[:120]}")
        suffix = mimetypes.guess_extension(content_type) or ".bin"
        fd, path = tempfile.mkstemp(prefix="tp-remote-", suffix=suffix)
        total = 0
        try:
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(
                            f"remote media exceeds {max_bytes} bytes: {url[:120]}"
                        )
                    out.write(chunk)
        except Exception:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
    return path


async def materialize_remote(item: MediaItem) -> Optional[MediaItem]:
    """Turn one RemoteUrl item into a bounded temporary LocalFile."""
    if not item.is_remote:
        return item
    try:
        path = await asyncio.to_thread(_download_remote, str(item.source.url))
    except Exception as exc:  # noqa: BLE001 - bounded remote fallback must fail the item cleanly
        logger.warning("remote media materialization failed: %s", exc)
        return None
    name = getattr(item.source, "filename", None) or os.path.basename(item.source.url) or "remote"
    return MediaItem(
        item.kind,
        LocalFile(path, name, temporary=True),
        item.spoiler,
    )


async def _recover_rejected_photo(sender: "Sender", item, *,
                                  reply_to: Optional[int],
                                  caption: Optional[str],
                                  reply_markup: Optional[object] = None):
    """ONE bounded re-process of a photo Telegram itself rejected.

    Telegram's verdict is the authority (the artifact already passed local
    validation), so a refused photo gets exactly one smaller derivative and one
    retry as a photo; only if that is refused too does the artwork ship as a
    document instead of failing the whole delivery. Any other error propagates
    untouched. May raise :class:`NetworkFailure` from the retry itself.
    """
    path = item.local_path
    if item.kind is not MediaKind.PHOTO or not path:
        return None
    derivative = retry_photo_derivative(path)
    if derivative is None:
        return None
    name = f"{os.path.splitext(item.filename or 'image')[0]}.jpg"
    retry_item = MediaItem(
        MediaKind.PHOTO,
        LocalFile(derivative, name, original_path=path, temporary=True),
        item.spoiler,
    )
    try:
        try:
            kwargs = {"reply_to": reply_to, "caption": caption}
            if reply_markup is not None:
                kwargs["reply_markup"] = reply_markup
            return await sender.send_single(retry_item, **kwargs)
        except NetworkFailure:
            raise
        except Exception:
            document = MediaItem(
                MediaKind.DOCUMENT,
                LocalFile(path, item.filename or "file", original_path=path),
                False,
            )
            return await sender.send_single(document, reply_to=reply_to,
                                            caption=caption)
    finally:
        try:
            os.unlink(derivative)
        except OSError:
            pass


async def _send_with_remote_fallback(
    sender: "Sender",
    item: MediaItem,
    *,
    reply_to: Optional[int],
    caption: Optional[str],
    reply_markup: Optional[object] = None,
) -> Optional[DeliveredMessage]:
    """One bounded remote→local retry when Telegram cannot fetch a URL."""
    materialized = await materialize_remote(item)
    if materialized is None:
        return None
    try:
        kwargs = {"reply_to": reply_to, "caption": caption}
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        return await sender.send_single(materialized, **kwargs)
    finally:
        path = materialized.local_path
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass


async def execute_plan(
    plan: DeliveryPlan,
    sender: Sender,
    *,
    caption: Optional[str] = None,
    root_reply_markup: Optional[object] = None,
    on_sent: Optional[OnSent] = None,
) -> DeliveryResult:
    if not plan.batches:
        return DeliveryResult.failed("nothing to deliver", retryable=False)

    sent: List[DeliveredMessage] = []
    main_message: Optional[DeliveredMessage] = None
    previous_id: Optional[int] = None

    for batch in plan.batches:
        if plan.reply_mode is ReplyMode.POST:
            reply_to = plan.anchor_message_id or (
                main_message.message_id if main_message else None
            )
        else:
            reply_to = (
                previous_id if previous_id is not None else plan.anchor_message_id
            )

        # The caption belongs to the first message of the whole delivery only.
        batch_caption = caption if main_message is None else None
        # root_reply_markup is a Presentation-only decoration: it may attach to
        # the FIRST message of the entire delivery (the root) and only when that
        # root is a single message. Albums cannot carry a reply_markup, and
        # overflow / discussion replies must never inherit the root navigation
        # (§root-only-navigation). A novel root is always a single message, so a
        # button attaches there and nowhere else.
        root_markup = (
            root_reply_markup
            if (main_message is None and not batch.is_album and root_reply_markup is not None)
            else None
        )
        messages: Optional[List[DeliveredMessage]] = None

        if batch.is_album:
            try:
                album_kwargs = {"reply_to": reply_to, "caption": batch_caption}
                if root_markup is not None:
                    album_kwargs["reply_markup"] = root_markup
                messages = await sender.send_album(batch, **album_kwargs)
            except NetworkFailure as exc:
                result = DeliveryResult.uncertain(
                    "album send response lost; Telegram may have accepted it",
                    known_messages=sent,
                )
                result.error = getattr(exc, "original", None) or exc
                return result
            except Exception as exc:
                # A deterministic rejection is not permission to change topology.
                # Keep the album intact for explicit recovery; never scatter it.
                logger.warning(
                    "delivery layout=failed method=send_media_group items=%d "
                    "reply_mode=%s reply_to=%s fallback=disabled error_type=%s reason=%s",
                    len(batch.items), plan.reply_mode.value, reply_to,
                    type(exc).__name__, redact_text(str(exc))[:300],
                )
                result = DeliveryResult.failed(
                    f"album rejected ({type(exc).__name__}): "
                    f"{redact_text(str(exc))[:300]}; single-message fallback disabled",
                    retryable=True, known_messages=sent,
                )
                result.error = exc
                return result

        if messages is not None and len(messages) != len(batch.items):
            return DeliveryResult.uncertain(
                f"album returned {len(messages)} messages for "
                f"{len(batch.items)} items",
                known_messages=sent + messages,
            )

        if messages is None:
            messages = []
            for index, item in enumerate(batch.items):
                if index == 0:
                    item_reply = reply_to
                elif plan.reply_mode is ReplyMode.POST:
                    item_reply = (
                        reply_to if reply_to is not None else messages[0].message_id
                    )
                else:
                    item_reply = messages[-1].message_id
                item_caption = batch_caption if index == 0 else None
                item_markup = root_markup if index == 0 else None
                try:
                    single_kwargs = {"reply_to": item_reply, "caption": item_caption}
                    if item_markup is not None:
                        single_kwargs["reply_markup"] = item_markup
                    messages.append(
                        await sender.send_single(item, **single_kwargs)
                    )
                except NetworkFailure as exc:
                    if item.is_remote and is_remote_fetch_error(exc):
                        remote_fallback = await _send_with_remote_fallback(
                            sender, item, reply_to=item_reply, caption=item_caption,
                            reply_markup=item_markup,
                        )
                        if remote_fallback is not None:
                            messages.append(remote_fallback)
                            continue
                    result = DeliveryResult.uncertain(
                        "message send response lost; Telegram may have accepted it",
                        known_messages=sent + messages,
                    )
                    result.error = getattr(exc, "original", None) or exc
                    return result
                except Exception as exc:
                    recovered = None
                    if is_photo_constraint_error(exc):
                        try:
                            recovered = await _recover_rejected_photo(
                                sender, item, reply_to=item_reply,
                                caption=item_caption, reply_markup=item_markup,
                            )
                        except NetworkFailure as net_exc:
                            result = DeliveryResult.uncertain(
                                "photo retry response lost; Telegram may have "
                                "accepted it",
                                known_messages=sent + messages,
                            )
                            result.error = (getattr(net_exc, "original", None)
                                            or net_exc)
                            return result
                    if recovered is not None:
                        messages.append(recovered)
                        continue
                    if item.is_remote and is_remote_fetch_error(exc):
                        remote_fallback = await _send_with_remote_fallback(
                            sender, item, reply_to=item_reply, caption=item_caption,
                            reply_markup=item_markup,
                        )
                        if remote_fallback is not None:
                            messages.append(remote_fallback)
                            continue
                        return DeliveryResult.failed(
                            f"remote media unavailable: {exc}",
                            retryable=True,
                            known_messages=sent + messages,
                        )
                    # Certain failure with known landed messages; the caller
                    # decides rollback/retry without guessing delivery state.
                    return DeliveryResult.failed(
                        str(exc), retryable=True,
                        known_messages=sent + messages,
                    )

        for message in messages:
            sent.append(message)
            if main_message is None:
                main_message = message
            previous_id = message.message_id
        if on_sent is not None:
            on_sent(messages)

    return DeliveryResult.delivered(sent, main_message)
