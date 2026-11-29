"""Bind Telegram buttons to the current submission message in PTB user data."""

from telepost.telegram.callback_feedback import answer_callback
from ui.i18n import tr


SUBMISSION_CALLBACKS = r"^(?:submission_(?:preview|tags)|publish|cancel|toggle_(?:anon|spoiler)|edit_(?:tag|title|note|link|media))$"
_CONTROL = "submission_control_message"


def remember_control(context, chat_id: int, message_id: int) -> None:
    user_data = getattr(context, "user_data", None)
    if user_data is not None:
        user_data[_CONTROL] = (chat_id, message_id)


def clear_control(context) -> None:
    user_data = getattr(context, "user_data", None)
    if user_data is not None:
        user_data.pop(_CONTROL, None)


def is_current_control(update, context) -> bool:
    message = update.effective_message
    return (
        message is not None
        and context.user_data.get(_CONTROL) == (message.chat_id, message.message_id)
    )


async def answer_stale_submission(update, context) -> None:
    await answer_callback(
        update.callback_query,
        tr('这个按钮已过期。请用最近一条投稿消息上的按钮，或点「开始投稿」继续。'),
        show_alert=True,
    )
