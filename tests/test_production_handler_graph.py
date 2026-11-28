"""Submission-owned updates must stop at the production handler graph."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram import (
    CallbackQuery, Chat, Document, InlineKeyboardMarkup, Message, MessageEntity, MessageOriginHiddenUser,
    PhotoSize, Update, User,
)
from telegram.error import BadRequest, TimedOut
from telegram.ext import Application, ConversationHandler

from main import setup_application
from models.state import STATE


class _RecordingBot:
    def __init__(self):
        self.id = 777
        self.username = self.name = "testbot"
        self.outbox = []
        self.keyboards = []
        self.answers = []
        self.control_id = None
        self._mid = 100

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    def _message(self):
        self._mid += 1
        message = MagicMock()
        message.message_id = self._mid
        return message

    async def send_message(self, chat_id, text, **kwargs):
        self.outbox.append(text)
        keyboard = kwargs.get("reply_markup")
        self.keyboards.append(keyboard)
        message = self._message()
        if isinstance(keyboard, InlineKeyboardMarkup):
            self.control_id = message.message_id
        return message

    async def edit_message_text(self, text, **kwargs):
        self.outbox.append(text)
        keyboard = kwargs.get("reply_markup")
        self.keyboards.append(keyboard)
        if isinstance(keyboard, InlineKeyboardMarkup):
            self.control_id = kwargs["message_id"]
        return self._message()

    async def send_photo(self, **kwargs):
        return self._message()

    async def send_document(self, **kwargs):
        return self._message()

    async def send_media_group(self, *, media, **kwargs):
        return [self._message() for _ in media]

    async def answer_callback_query(self, **kwargs):
        self.answers.append(kwargs.get("text"))
        return True


def _message_update(text=None, *, photo=False, update_id=1, chat_type="private", **fields):
    user = User(id=42, is_bot=False, first_name="T", username="tester")
    chat = Chat(id=42 if chat_type == "private" else -42, type=chat_type)
    kwargs = dict(message_id=update_id, date=0, chat=chat, from_user=user, text=text, **fields)
    if text and text.startswith("/"):
        kwargs["entities"] = (
            MessageEntity(type="bot_command", offset=0, length=len(text.split()[0])),
        )
    if photo:
        kwargs["photo"] = (
            PhotoSize(file_id=f"ph{update_id}", file_unique_id=f"u{update_id}", width=10, height=10),
        )
    return Update(update_id=update_id, message=Message(**kwargs))


def _callback_update(bot, data, update_id=10, *, message_id=None):
    user = User(id=42, is_bot=False, first_name="T", username="tester")
    chat = Chat(id=42, type="private")
    message = Message(message_id=message_id or bot.control_id, date=0, chat=chat, from_user=user, text="preview")
    query = CallbackQuery(
        id=f"cq{update_id}", from_user=user, chat_instance="ci", message=message, data=data
    )
    return Update(update_id=update_id, callback_query=query)


def _inject(update, bot):
    update.set_bot(bot)
    if update.message:
        update.message.set_bot(bot)
    if update.callback_query:
        update.callback_query.set_bot(bot)
        update.callback_query.message.set_bot(bot)


@pytest.fixture
async def production_app(monkeypatch, tmp_path):
    from database import db_manager
    import handlers.mode_selection as mode_selection

    monkeypatch.setattr(db_manager, "DB_PATH", str(tmp_path / "submission.db"))
    monkeypatch.setattr(mode_selection, "is_blacklisted", lambda _user_id: False)
    await db_manager.init_db()

    bot = _RecordingBot()
    app = Application.builder().bot(bot).build()
    setup_application(app)
    await app.initialize()
    try:
        yield app, bot
    finally:
        await app.shutdown()


async def _process(app, bot, update):
    _inject(update, bot)
    await app.process_update(update)


def _submission_conversation(app):
    return next(handler for handler in app.handlers[2] if isinstance(handler, ConversationHandler))


@pytest.mark.asyncio
async def test_forwarded_album_starts_draft_and_imports_caption_and_tags(production_app, monkeypatch):
    from handlers import review
    from telepost.domain.submission import SubmissionDisposition
    from utils.submission import get_session

    monkeypatch.setattr("handlers.publish.chat_disposition", lambda: SubmissionDisposition.REVIEW_REQUIRED)
    enqueue = AsyncMock(return_value={"review_id": 1})
    monkeypatch.setattr(review, "queue_review_from_file_ids", enqueue)
    app, bot = production_app
    forwarded = MessageOriginHiddenUser(datetime.now(timezone.utc), "Example")
    caption = "🎨 示例 #海岸 #Sketch"
    await _process(app, bot, _message_update(
        photo=True, media_group_id="album", forward_origin=forwarded, update_id=20,
        caption=caption,
        caption_entities=[MessageEntity("hashtag", 6, 3), MessageEntity("hashtag", 10, 7)],
    ))
    await _process(app, bot, _message_update(
        photo=True, media_group_id="album", forward_origin=forwarded, update_id=21,
    ))
    await _process(app, bot, _message_update(
        update_id=22, forward_origin=forwarded, caption="#sketch #纸张",
        caption_entities=[MessageEntity("hashtag", 0, 7), MessageEntity("hashtag", 8, 3)],
        document=Document("d1", "du1", file_name="example.pdf", mime_type="application/pdf"),
    ))
    assert len(bot.outbox) == 3
    assert "草稿已有标签" in bot.outbox[-1]
    assert bot.keyboards[-1].inline_keyboard[0][0].callback_data == "submission_preview"
    draft = await get_session(42)
    assert draft["image_id"] == '["photo:ph20", "photo:ph21"]'
    assert draft["document_id"] == '["document:d1:example.pdf"]'
    assert draft["note"] == caption
    assert draft["tags"] == "#海岸 #sketch #纸张"
    assert draft["title"] == draft["link"] == ""

    await _process(app, bot, _callback_update(bot, "submission_preview"))
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["PREVIEW"]
    assert bot.keyboards[-1].inline_keyboard[0][0].callback_data == "publish"
    assert not any("未知操作" in text for text in bot.outbox)
    enqueue.assert_not_awaited()

    await _process(app, bot, _callback_update(bot, "publish", update_id=25))
    enqueue.assert_awaited_once()
    submitted = enqueue.await_args.kwargs
    assert submitted["tags"] == "#海岸 #sketch #纸张"
    assert submitted["note"] == caption
    assert submitted["title"] == submitted["link"] == ""
    assert await get_session(42) is None


@pytest.mark.asyncio
async def test_direct_photo_requires_tags_and_replayed_update_cannot_restart_draft(production_app):
    from utils.submission import get_session

    app, bot = production_app
    await _process(app, bot, _message_update(photo=True, update_id=20))
    await _process(app, bot, _message_update(photo=True, update_id=20))
    assert (await get_session(42))["image_id"] == '["photo:ph20"]'
    assert bot.keyboards[-1].inline_keyboard[0][0].callback_data == "submission_tags"
    await _process(app, bot, _callback_update(bot, "submission_tags"))
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["EDIT"]
    assert "填好后会显示投稿预览" in bot.outbox[-1]
    await _process(app, bot, _message_update("#海岸", update_id=23))
    assert bot.keyboards[-1].inline_keyboard[0][0].callback_data == "publish"
    await _process(app, bot, _callback_update(bot, "cancel"))
    await _process(app, bot, _message_update(photo=True, update_id=20))
    assert await get_session(42) is None


@pytest.mark.asyncio
async def test_old_submission_buttons_cannot_act_on_the_current_draft(production_app, monkeypatch):
    from handlers import review
    from telepost.domain.submission import SubmissionDisposition
    from utils.submission import get_session

    monkeypatch.setattr("handlers.publish.chat_disposition", lambda: SubmissionDisposition.REVIEW_REQUIRED)
    enqueue = AsyncMock(return_value={"review_id": 1})
    monkeypatch.setattr(review, "queue_review_from_file_ids", enqueue)
    app, bot = production_app
    await _process(app, bot, _message_update(photo=True, update_id=30))
    old_receipt = bot.control_id
    await _process(app, bot, _message_update(photo=True, update_id=31))
    await _process(app, bot, _callback_update(bot, "submission_tags", 32, message_id=old_receipt))
    assert "已过期" in bot.answers[-1]
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["UPLOAD"]

    await _process(app, bot, _callback_update(bot, "submission_tags", 33))
    await _process(app, bot, _callback_update(bot, "submission_tags", 34))
    assert "已过期" in bot.answers[-1]
    await _process(app, bot, _message_update("#海岸", update_id=35))
    old_preview = bot.control_id
    await _process(app, bot, _message_update("📝 开始投稿", update_id=36))
    await _process(app, bot, _callback_update(bot, "submission_preview", 37))
    assert bot.control_id != old_preview

    await _process(app, bot, _callback_update(bot, "publish", 38, message_id=old_preview))
    await _process(app, bot, _callback_update(bot, "cancel", 39, message_id=old_preview))
    assert all("已过期" in answer for answer in bot.answers[-2:])
    assert (await get_session(42))["tags"] == "#海岸"
    enqueue.assert_not_awaited()
    await _process(app, bot, _callback_update(bot, "publish", 40))
    enqueue.assert_awaited_once()


@pytest.mark.asyncio
async def test_submission_recovers_from_receipt_timeout_and_uneditable_preview(production_app, monkeypatch):
    from utils.submission import get_session, update_fields

    app, bot = production_app
    with monkeypatch.context() as patch:
        patch.setattr(bot, "send_message", AsyncMock(side_effect=TimedOut()))
        await _process(app, bot, _message_update(photo=True, update_id=50))
    assert (await get_session(42))["image_id"] == '["photo:ph50"]'
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["UPLOAD"]
    await update_fields(42, tags="#海岸")
    await _process(app, bot, _message_update("📝 开始投稿", update_id=51))
    receipt = bot.control_id
    with monkeypatch.context() as patch:
        patch.setattr(bot, "edit_message_text", AsyncMock(side_effect=BadRequest("Message to edit not found")))
        await _process(app, bot, _callback_update(bot, "submission_preview", 52))
    assert bot.control_id != receipt
    assert bot.keyboards[-1].inline_keyboard[0][0].callback_data == "publish"
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["PREVIEW"]


@pytest.mark.asyncio
async def test_forwarded_text_group_media_and_blocked_file_do_not_start_submission(production_app):
    from utils.submission import get_session

    app, bot = production_app
    forwarded = MessageOriginHiddenUser(datetime.now(timezone.utc), "Example")
    await _process(app, bot, _message_update("示例文字", forward_origin=forwarded, update_id=20))
    await _process(app, bot, _message_update(photo=True, chat_type="group", update_id=21))
    await _process(app, bot, _message_update(
        update_id=22, caption="#示例",
        document=Document("d2", "du2", file_name="example.exe", mime_type="image/gif"),
    ))
    assert await get_session(42) is None
    assert not _submission_conversation(app)._conversations
    assert any("已被自动拦截" in text for text in bot.outbox)


@pytest.mark.asyncio
async def test_start_submission_is_owned_once_by_production_graph(production_app):
    app, bot = production_app

    await _process(app, bot, _message_update("📝 开始投稿"))

    assert sum("请直接上传内容" in text for text in bot.outbox) == 1
    assert not any("我没看懂" in text for text in bot.outbox)
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["UPLOAD"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["UPLOAD", "PREVIEW", "EDIT"])
async def test_start_submission_menu_resumes_existing_draft(production_app, phase):
    from utils.submission import get_session, update_fields

    app, bot = production_app
    await _process(app, bot, _message_update(photo=True, update_id=20))
    await update_fields(42, tags="#海岸", note="示例简介")
    if phase != "UPLOAD":
        await _process(app, bot, _callback_update(bot, "submission_preview", update_id=21))
    if phase == "EDIT":
        await _process(app, bot, _callback_update(bot, "edit_note", update_id=22))
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE[phase]
    bot.outbox.clear()

    await _process(app, bot, _message_update("📝 开始投稿", update_id=23))

    assert len(bot.outbox) == 1
    assert "已存为投稿草稿" in bot.outbox[0]
    assert bot.keyboards[-1].inline_keyboard[0][0].callback_data == "submission_preview"
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["UPLOAD"]
    draft = await get_session(42)
    assert draft["image_id"] == '["photo:ph20"]'
    assert draft["tags"] == "#海岸"
    assert draft["note"] == "示例简介"


@pytest.mark.asyncio
async def test_start_submission_menu_opens_new_draft_after_expiration(production_app):
    from database.db_manager import get_db
    from utils.submission import get_session

    app, bot = production_app
    await _process(app, bot, _message_update(photo=True, update_id=20))
    async with get_db() as conn:
        await conn.execute("UPDATE submissions SET timestamp=1 WHERE user_id=42")
    bot.outbox.clear()

    await _process(app, bot, _message_update("📝 开始投稿", update_id=21))

    assert any("已超时" in text for text in bot.outbox)
    assert "请直接上传内容" in bot.outbox[-1]
    assert (await get_session(42))["image_id"] == "[]"


@pytest.mark.asyncio
@pytest.mark.parametrize("button", ["📝 New submission", "📝 开始投稿"])
async def test_english_bot_keyboard_completes_submission_flow(production_app, monkeypatch, button):
    from config import settings
    monkeypatch.setattr(settings, "BOT_LANGUAGE", "en")
    app, bot = production_app
    await _process(app, bot, _message_update(button))
    assert sum("Upload your content" in text for text in bot.outbox) == 1
    await _process(app, bot, _message_update(photo=True, update_id=2))
    await _process(app, bot, _message_update("/done_media", update_id=3))
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["PREVIEW"]
    bot.outbox.clear()
    await _process(app, bot, _callback_update(bot, "edit_tag"))
    assert sum("Send new tags" in text for text in bot.outbox) == 1
    await _process(app, bot, _message_update("#中文标签, test", update_id=11))
    assert any("Tags updated" in text for text in bot.outbox)
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["PREVIEW"]
    assert not any("could not understand" in text for text in bot.outbox)


@pytest.mark.asyncio
async def test_edit_tag_is_owned_once_by_production_graph(production_app):
    app, bot = production_app
    await _process(app, bot, _message_update("📝 开始投稿"))
    await _process(app, bot, _message_update(photo=True, update_id=2))
    await _process(app, bot, _message_update("/done_media", update_id=3))
    bot.outbox.clear()

    await _process(app, bot, _callback_update(bot, "edit_tag"))

    assert sum("请发送新的标签" in text for text in bot.outbox) == 1
    assert not any("未知操作" in text for text in bot.outbox)
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["EDIT"]

    await _process(app, bot, _message_update("#新标签, 测试", update_id=11))
    assert any("标签已更新" in text for text in bot.outbox)
    assert _submission_conversation(app)._conversations[(42, 42)] == STATE["PREVIEW"]
