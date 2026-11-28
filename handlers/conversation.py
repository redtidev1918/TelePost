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
from handlers.upload import handle_private_upload, handle_upload, done_upload, skip_upload, prompt_upload
from handlers.preview_handlers import (
    handle_edit_field_callback,
    handle_edit_input,
    handle_toggle_anon,
    handle_toggle_spoiler,
)
from handlers.publish import publish_submission
from handlers.command_handlers import cancel

_SUBMISSION_MEDIA = filters.UpdateType.MESSAGE & (
    filters.PHOTO | filters.VIDEO | filters.ANIMATION | filters.AUDIO
    | filters.Document.ALL
)
PRIVATE_SUBMISSION_MEDIA = filters.ChatType.PRIVATE & _SUBMISSION_MEDIA


def _exclusive(callback):
    """Commit the next conversation state and stop later handler groups."""
    async def exclusive(update, context):
        raise ApplicationHandlerStop(await callback(update, context))

    return exclusive


def build_submission_conversation(*, persistent: bool = False) -> ConversationHandler:
    """构建私聊附件、/submit 与「开始投稿」共用的投稿会话。

    persistent=True 需要宿主 Application 已挂载 persistence（PTB 硬性要求）；
    生产 main.py 总是先挂 PicklePersistence 再 setup_application，由后者按
    ``application.persistence`` 决定传值。
    """
    private_upload = MessageHandler(
        PRIVATE_SUBMISSION_MEDIA, _exclusive(handle_private_upload),
    )
    return ConversationHandler(
        entry_points=[
            private_upload,
            CommandHandler("submit", _exclusive(submit)),
            # 底部菜单按钮"📝 开始投稿"（ReplyKeyboard 文本）必须作为 entry 进入
            # 状态机，否则只建 DB 会话、不建立内存状态，随后媒体会掉出状态机。
            MessageHandler(
                filters.TEXT & ~filters.COMMAND & filters.Regex(r"(?:开始投稿|New submission)\s*$"),
                _exclusive(submit),
            ),
        ],
        states={
            STATE["UPLOAD"]: [
                CommandHandler("done_media", _exclusive(done_upload)),
                CommandHandler("skip_media", _exclusive(skip_upload)),
                CallbackQueryHandler(_exclusive(done_upload), pattern="^submission_(preview|tags)$"),
                private_upload,
                MessageHandler(_SUBMISSION_MEDIA, _exclusive(handle_upload)),
                MessageHandler(filters.TEXT & ~filters.COMMAND, _exclusive(prompt_upload)),
            ],
            STATE["PREVIEW"]: [
                private_upload,
                CallbackQueryHandler(_exclusive(publish_submission), pattern="^publish$"),
                CallbackQueryHandler(_exclusive(cancel), pattern="^cancel$"),
                CallbackQueryHandler(_exclusive(handle_toggle_anon), pattern="^toggle_anon$"),
                CallbackQueryHandler(_exclusive(handle_toggle_spoiler), pattern="^toggle_spoiler$"),
                CallbackQueryHandler(_exclusive(handle_edit_field_callback), pattern="^edit_(tag|title|note|link|media)$"),
            ],
            STATE["EDIT"]: [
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
