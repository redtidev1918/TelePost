"""
上传阶段（UPLOAD 状态）：统一接收媒体与文档。

取代原 media_handlers / document_handlers 两套互转逻辑——归类走
utils.submission.classify_message 单一实现，媒体与文档共享一个状态。
"""
import logging

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, MessageEntity, ReplyKeyboardRemove, Update
from telegram.error import TelegramError
from telegram.ext import ConversationHandler, CallbackContext

from config.settings import (
    BOT_MODE,
    MODE_MEDIA,
    MODE_DOCUMENT,
    ALLOWED_FILE_TYPES,
    BLOCKED_FILE_TYPES,
    MAX_SUBMISSION_FILES,
)
from models.state import STATE
from handlers.mode_selection import can_start_submission, submit
from handlers.submission_controls import clear_control, remember_control
from ui.i18n import tr
from ui.messages import MessageFormatter
from utils.file_validator import create_file_validator
from utils.submission import classify_message, entry_kind, append_entry, get_session

logger = logging.getLogger(__name__)

_file_validator = create_file_validator(ALLOWED_FILE_TYPES, BLOCKED_FILE_TYPES)


def _upload_actions(has_tags: bool) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            tr('预览投稿') if has_tags else tr('填写标签'),
            callback_data="submission_preview" if has_tags else "submission_tags",
        ),
    ]])


async def _send_upload_control(message, context, text: str, has_tags: bool) -> None:
    clear_control(context)
    try:
        sent = await message.reply_text(
            text, parse_mode="HTML", reply_markup=_upload_actions(has_tags),
        )
    except TelegramError:
        logger.warning("投稿草稿已保存，发送操作按钮失败", exc_info=True)
    else:
        remember_control(context, message.chat_id, sent.message_id)


async def open_submission_menu(update: Update, context: CallbackContext) -> int:
    """打开投稿菜单入口，存在草稿时恢复上传操作。"""
    draft = await get_session(update.effective_user.id)
    if draft is None:
        return await submit(update, context)
    if not await can_start_submission(update, context, consume_quota=False):
        return ConversationHandler.END
    context.user_data.pop("edit_field", None)
    total = len(_parse(draft["image_id"])) + len(_parse(draft["document_id"]))
    if total:
        has_tags = bool((draft["tags"] or "").strip())
        await _send_upload_control(
            update.message, context, MessageFormatter.upload_received(total, has_tags=has_tags),
            has_tags,
        )
    else:
        clear_control(context)
        await update.message.reply_text(
            MessageFormatter.submit_hint(BOT_MODE, MAX_SUBMISSION_FILES), parse_mode="HTML",
            reply_markup=ReplyKeyboardRemove(),
        )
    return STATE["UPLOAD"]


async def handle_private_upload(update: Update, context: CallbackContext) -> int | None:
    return await handle_upload(update, context, auto_start=True)


async def handle_upload(update: Update, context: CallbackContext, *,
                        auto_start: bool = False) -> int | None:
    """接收一条媒体/文档消息，归类后追加到会话。"""
    user_id = update.effective_user.id
    message = update.message
    unchanged = None if auto_start else STATE["UPLOAD"]

    # Check Telegram file metadata before MIME-based media classification.
    attachment = message.document or message.video or message.animation or message.audio
    if attachment and _file_validator.is_blocked(attachment.file_name, attachment.mime_type):
        await message.reply_text(
            MessageFormatter.upload_blocked_type(attachment.file_name, ""),
            parse_mode="HTML",
        )
        return unchanged

    entry = classify_message(message)
    if entry is None:
        await message.reply_text(
            MessageFormatter.upload_supported_types(),
            parse_mode="HTML",
        )
        return unchanged

    kind = entry_kind(entry)

    # 模式限制（BOT_MODE 为部署级配置）
    if kind == "document":
        if BOT_MODE == MODE_MEDIA:
            await message.reply_text(MessageFormatter.upload_mode_limited("document"), parse_mode="HTML")
            return unchanged
        if not _file_validator.validate(message.document.file_name, message.document.mime_type)[0]:
            await message.reply_text(
                "⚠️ 不支持的文件类型。\n\n允许：" + _file_validator.get_allowed_types_description()
            )
            return unchanged
    elif BOT_MODE == MODE_DOCUMENT:
        await message.reply_text(MessageFormatter.upload_mode_limited("media"), parse_mode="HTML")
        return unchanged

    session = await get_session(user_id)
    has_tags = bool(session and (session["tags"] or "").strip())
    start_options = {}
    other_count = 0
    if session is None:
        if not auto_start:
            await message.reply_text(MessageFormatter.session_expired(), parse_mode="HTML")
            return ConversationHandler.END
        if not await can_start_submission(update, context):
            return ConversationHandler.END
        user = update.effective_user
        username = user.username or user.first_name or f"user{user_id}"
        start_options["start_session"] = (username, BOT_MODE.lower())
        context.user_data.pop("preview_media_sent", None)
    else:
        media_count = len(_parse(session["image_id"]))
        doc_count = len(_parse(session["document_id"]))
        other_count = media_count if kind == "document" else doc_count
        if media_count + doc_count >= MAX_SUBMISSION_FILES:
            await _send_upload_control(
                message, context, MessageFormatter.upload_max_files(MAX_SUBMISSION_FILES), has_tags,
            )
            return STATE["UPLOAD"]

    caption = getattr(message, "caption", None)
    hashtags = ()
    if isinstance(caption, str) and caption:
        hashtags = tuple(message.parse_caption_entities(types=[MessageEntity.HASHTAG]).values())
    count = await append_entry(user_id, entry,
                               update_id=getattr(update, "update_id", None),
                               caption=caption if isinstance(caption, str) else "",
                               caption_tags=hashtags,
                               **start_options)
    if count == 0:
        if start_options:
            return ConversationHandler.END  # Replay after the original draft was closed.
        await message.reply_text(MessageFormatter.session_expired(), parse_mode="HTML")
        return ConversationHandler.END

    if hashtags and not has_tags:
        draft = await get_session(user_id)
        has_tags = bool(draft and (draft["tags"] or "").strip())
    await _send_upload_control(
        message, context, MessageFormatter.upload_received(count + other_count, has_tags=has_tags),
        has_tags,
    )
    return STATE["UPLOAD"]


async def done_upload(update: Update, context: CallbackContext) -> int:
    """完成上传：校验至少有内容后进入预览。"""
    user_id = update.effective_user.id
    session = await get_session(user_id)
    query = update.callback_query
    start_tag_edit = (
        query and query.data == "submission_tags"
        and session and not (session["tags"] or "").strip()
    )
    if query:
        try:
            await query.answer()
        except TelegramError:
            logger.debug("上传继续按钮确认失败", exc_info=True)
    message = update.effective_message
    if session is None:
        await message.reply_text(MessageFormatter.session_expired(), parse_mode="HTML")
        return ConversationHandler.END

    media_count = len(_parse(session["image_id"]))
    doc_count = len(_parse(session["document_id"]))

    if BOT_MODE == MODE_MEDIA and not media_count:
        await message.reply_text(MessageFormatter.upload_requires_content("media"), parse_mode="HTML")
        return STATE["UPLOAD"]
    if BOT_MODE == MODE_DOCUMENT and not doc_count:
        await message.reply_text(MessageFormatter.upload_requires_content("document"), parse_mode="HTML")
        return STATE["UPLOAD"]
    if not media_count and not doc_count:
        await message.reply_text(MessageFormatter.upload_requires_content("any"), parse_mode="HTML")
        return STATE["UPLOAD"]

    from handlers.preview_handlers import begin_field_edit, show_submission_preview
    if start_tag_edit:
        return await begin_field_edit(update, context, "edit_tag", MessageFormatter.upload_tags_prompt())
    return await show_submission_preview(update, context, include_media=True)


async def skip_upload(update: Update, context: CallbackContext) -> int:
    """兼容旧指令，打开预览前仍须有附件。"""
    return await done_upload(update, context)


async def prompt_upload(update: Update, context: CallbackContext) -> int:
    """上传阶段收到文字时的提示。"""
    await update.message.reply_text(MessageFormatter.prompt_upload_text(), parse_mode="HTML")
    return STATE["UPLOAD"]


def _parse(raw):
    from utils.helper_functions import parse_json_list
    return parse_json_list(raw)
