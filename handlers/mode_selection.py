"""
入口处理：/start、/submit 与投稿模式提示。

会话状态只有 UPLOAD → PREVIEW → EDIT（见 models.state）。
上传阶段统一收媒体/文档（归类和限制见 handlers.upload），不再有
MEDIA/DOCUMENT 两套状态互转。
"""
from ui.i18n import tr
import logging
from datetime import datetime

from telegram import Update, ReplyKeyboardRemove
from telegram.ext import ConversationHandler, CallbackContext

from config.settings import (
    BOT_MODE,
    MODE_MEDIA,
    MODE_DOCUMENT,
    SUBMIT_LIMIT_PER_HOUR,
    MAX_SUBMISSION_FILES,
)
from models.state import STATE
from handlers.submission_controls import clear_control
from utils.blacklist import is_blacklisted
from utils.submission import create_session

logger = logging.getLogger(__name__)


async def can_start_submission(update: Update, context: CallbackContext, *,
                               consume_quota: bool = True) -> bool:
    user_id = update.effective_user.id
    if is_blacklisted(user_id):
        await update.message.reply_text(tr('⚠️ 您已被列入黑名单，无法投稿。'))
        return False

    # 投稿频率限制（内存滑动窗口，重启清零）
    if consume_quota and SUBMIT_LIMIT_PER_HOUR > 0:
        import time as _t
        now = _t.time()
        history = context.bot_data.setdefault("submit_times", {}).setdefault(user_id, [])
        history[:] = [t for t in history if now - t < 3600]
        if len(history) >= SUBMIT_LIMIT_PER_HOUR:
            await update.message.reply_text(
                tr('⚠️ 投稿过于频繁（每小时最多 {p0} 次），请稍后再试。').format(p0=SUBMIT_LIMIT_PER_HOUR)
            )
            return False
        history.append(now)
    return True


async def submit(update: Update, context: CallbackContext) -> int:
    """开始新投稿：建会话 → 进入上传阶段。"""
    if not await can_start_submission(update, context):
        return ConversationHandler.END

    user = update.effective_user
    username = user.username or user.first_name or f"user{user.id}"
    try:
        await create_session(user.id, username, BOT_MODE.lower())
    except Exception as e:
        logger.error(f"初始化会话失败: {e}", exc_info=True)
        await update.message.reply_text(tr('❌ 初始化失败，请稍后再试'))
        return ConversationHandler.END

    # 每次 /submit 是一次新投稿：清除上一个会话的“已发媒体预览”标记，
    # 否则再次投稿时真实媒体预览不会重新发送。
    context.user_data.pop("preview_media_sent", None)
    clear_control(context)

    await update.message.reply_text(_upload_hint(BOT_MODE), parse_mode="HTML", reply_markup=ReplyKeyboardRemove())
    return STATE["UPLOAD"]


def _upload_hint(mode: str) -> str:
    """投稿上传阶段提示（兼容旧调用，内容收敛到 ui.messages）。"""
    from ui.messages import MessageFormatter
    return MessageFormatter.submit_hint(mode, MAX_SUBMISSION_FILES)


async def start(update: Update, context: CallbackContext) -> int:
    """/start：显示欢迎与命令清单（不进投稿会话）。"""
    logger.info(f"收到 /start，user_id: {update.effective_user.id}")
    user = update.effective_user
    username = user.username or user.first_name or f"user{user.id}"

    if is_blacklisted(user.id):
        await update.message.reply_text(tr('⚠️ 您已被列入黑名单，无法使用。'))
        return ConversationHandler.END

    start_payload = (context.args or [""])[0].strip().lower()
    if start_payload == "miniapp":
        try:
            from ui.keyboards import Keyboards
            markup = Keyboards.miniapp_launch()
            if markup is not None:
                await update.message.reply_text(
                    tr('📱 点击下方按钮打开 Mini App 投稿。'),
                    parse_mode="HTML",
                    reply_markup=markup,
                )
                return ConversationHandler.END
        except Exception:
            logger.exception("Mini App launch keyboard failed")
    welcome = (
        tr("""👋 <b>你好，{p0}！</b>

我是投稿机器人，帮你把图文内容发布到频道。
直接发送或转发图片、文件即可开始投稿。

📚 <b>常用功能</b>
/submit 开始投稿
/search 搜索内容
/mystats 我的统计 · /myposts 我的投稿
/hot 热门排行 · /tags 标签云
/help 完整帮助 · /cancel 取消投稿

📱 <b>Mini App</b>：点击键盘的「📱 Mini App」，再点按钮即可打开。

💡 <i>更多指令见 /help。</i>""").format(p0=username)
    )
    try:
        from ui.keyboards import Keyboards
        reply_markup = Keyboards.main_menu()
    except Exception:
        reply_markup = ReplyKeyboardRemove()
    await update.message.reply_text(welcome, parse_mode="HTML", reply_markup=reply_markup)
    return ConversationHandler.END
