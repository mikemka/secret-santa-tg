import logging

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.types import ChatMemberUpdated

import settings
from database.actions import AssignmentError, reassign_blocked
from database.models import User


router = Router(name=__name__)
logger = logging.getLogger(__name__)


def is_blocked_error(error: Exception) -> bool:
    return isinstance(error, TelegramForbiddenError) and 'bot was blocked by the user' in error.message.lower()


async def notify(bot: Bot, chat_id: int, text: str) -> bool:
    try:
        await bot.send_message(chat_id=chat_id, text=text, parse_mode=None)
    except (TelegramAPIError, OSError):
        logger.exception('Could not send assignment notice to %s', chat_id)
        return False
    return True


async def notify_reassignment(bot: Bot, santa: User, recipient: User) -> str:
    santa_ok = await notify(
        bot, santa.tg_id,
        f'Ваш прежний подопечный выбыл. Новый подопечный — '
        f'{recipient.name} {recipient.surname} {recipient.additional_info}.\n'
        'Чтобы написать ему, используйте /send_recipient.',
    )
    recipient_ok = await notify(
        bot, recipient.tg_id,
        'У вас новый Тайный Санта! Чтобы написать ему, используйте /send_santa. '
        'Если вы уже отправляли пожелания, отправьте их ещё раз.',
    )
    report = ''
    if not santa_ok:
        report += '\nНе удалось уведомить Санту.'
    if not recipient_ok:
        report += '\nНе удалось уведомить подопечного.'
    return report


async def handle_block(bot: Bot, tg_id: int) -> None:
    try:
        pair = await reassign_blocked(tg_id)
    except AssignmentError as error:
        logger.warning('Cannot reassign blocked participant %s: %s', tg_id, error)
        await notify(bot, settings.ADMIN_GROUP_ID, f'Блокировка бота пользователем {tg_id}. {error} Нужна ручная проверка.')
        return
    if pair is None:
        return

    # Telegram calls happen after commit. A failed notice must not undo the draw.
    santa, recipient = pair
    report = f'Участник {tg_id} заблокировал бота. Новая пара по ID в базе: {santa.id} → {recipient.id}.'
    report += await notify_reassignment(bot, santa, recipient)
    await notify(bot, settings.ADMIN_GROUP_ID, report)


@router.my_chat_member(F.chat.type == ChatType.PRIVATE, F.new_chat_member.status == ChatMemberStatus.KICKED)
async def bot_blocked(event: ChatMemberUpdated, bot: Bot) -> None:
    await handle_block(bot, event.chat.id)
