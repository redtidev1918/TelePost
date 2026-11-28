"""
投稿会话状态机构建（UPLOAD → PREVIEW → EDIT）。

从 main.py 抽出，便于生产与集成测试复用同一份注册。
"""
from telegram import Update
from telegram.ext import (
    ApplicationHandlerStop,
    CommandHandler,
    ConversationHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
)

from models.state import STATE
from handlers.mode_selection import submit
from handlers.upload import (
    done_upload,
    handle_private_upload,
    handle_upload,
    open_submission_menu,
    prompt_upload,
    skip_upload,
)
from handlers.preview_handlers import (
    handle_edit_field_callback,
    handle_edit_input,
    handle_toggle_anon,
    handle_toggle_spoiler,
)
from handlers.publish import publish_submission
from handlers.command_handlers import cancel
from handlers.submission_controls import answer_stale_submission, clear_control, is_current_control

_SUBMISSION_MEDIA = filters.UpdateType.MESSAGE & (
    filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.AUDIO
    | filters.Document.ALL
)
PRIVATE_SUBMISSION_MEDIA = filters.ChatType.PRIVATE & _SUBMISSION_MEDIA
SUBMISSION_MENU = filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND & filters.Regex(
    r"^\s*(?:📝\s*)?(?:开始投稿|New submission)\s*$",
)


def _exclusive(callback):
    """Commit the next conversation state and stop later handler groups."""
    async def exclusive(update, context):
        next_state = await callback(update, context)
        if next_state == ConversationHandler.END:
            clear_control(context)
        raise ApplicationHandlerStop(next_state)

    return exclusive


def _current_control(callback):
    async def checked(update, context):
        if not is_current_control(update, context):
            await answer_stale_submission(update, context)
            return None
        return await callback(update, context)

    return _exclusive(checked)


def build_submission_conversation(*, persistent: bool = False) -> ConversationHandler:
    """构建私聊附件、/submit 与「开始投稿」共用的投稿会话。

    persistent=True 需要宿主 Application 已挂载 persistence（PTB 硬性要求）；
    生产 main.py 总是先挂 PicklePersistence 再 setup_application，由后者按
    ``application.persistence`` 决定传值。
    """
    private_upload = MessageHandler(
        PRIVATE_SUBMISSION_MEDIA, _exclusive(handle_private_upload),
    )
    menu = MessageHandler(SUBMISSION_MENU, _exclusive(open_submission_menu))
    return ConversationHandler(
        entry_points=[
            private_upload,
            CommandHandler("submit", _exclusive(submit)),
            menu,
        ],
        states={
            STATE["UPLOAD"]: [
                menu,
                CommandHandler("done_media", _exclusive(done_upload)),
                CommandHandler("skip_media", _exclusive(skip_upload)),
                CallbackQueryHandler(_current_control(done_upload), pattern="^submission_(preview|tags)$"),
                private_upload,
                MessageHandler(_SUBMISSION_MEDIA, _exclusive(handle_upload)),
                MessageHandler(filters.TEXT & ~filters.COMMAND, _exclusive(prompt_upload)),
            ],
            STATE["PREVIEW"]: [
                menu,
                private_upload,
                CallbackQueryHandler(_current_control(publish_submission), pattern="^publish$"),
                CallbackQueryHandler(_current_control(cancel), pattern="^cancel$"),
                CallbackQueryHandler(_current_control(handle_toggle_anon), pattern="^toggle_anon$"),
                CallbackQueryHandler(_current_control(handle_toggle_spoiler), pattern="^toggle_spoiler$"),
                CallbackQueryHandler(_current_control(handle_edit_field_callback), pattern="^edit_(tag|title|note|link|media)$"),
            ],
            STATE["EDIT"]: [
                menu,
                private_upload,
                MessageHandler(filters.TEXT & ~filters.COMMAND, _exclusive(handle_edit_input)),
                MessageHandler(_SUBMISSION_MEDIA, _exclusive(handle_edit_input)),
            ],
        },
        fallbacks=[CommandHandler("cancel", _exclusive(cancel))],
        name="submission_conversation",
        # §durable-inbox：会话状态经已挂载的 PicklePersistence 落盘，重启后
        # 投稿会话可继续。inbox worker 在标记 Update 完成前显式刷新持久化，
        # 使「业务已写库、状态未落盘」的崩溃窗口由重放收敛而不是丢失。
        persistent=persistent,
    )
