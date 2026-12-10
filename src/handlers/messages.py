import logging
from datetime import datetime
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import Message

from database.actions import get_or_create_user
from database.models import User, Message as ModelMessage
from handlers.assignments import handle_block, is_blocked_error
import keyboards
import settings


router = Router(name=__name__)
logger = logging.getLogger(__name__)
PAIR_UNAVAILABLE = 'Не удалось найти вашу пару. Обратитесь к организатору игры.'


async def show_recipient(message: Message, user: User) -> None:
    recipient = await User.get_or_none(id=user.secret_user_id, confirmed=True)
    if recipient is None:
        await message.answer(text=PAIR_UNAVAILABLE)
        return
    await message.answer(text=settings.TEXT_EVENT_STARTED.format(user=recipient))


@router.message(Command(commands=['start', 'help']))
async def start(message: Message) -> None:
    user = await get_or_create_user(message.from_user)
    
    if user.confirmed and user.secret_user_id:
        await show_recipient(message, user)
        return

    if not settings.REGISTRATION_START_DATE <= datetime.now() <= settings.REGISTRATION_END_DATE:
        await message.answer(text=settings.TEXT_REGISTRATION_CLOSED)
        return

    if not user.name and not user.status:
        await message.answer(
            text=settings.TEXT_START.format(user=escape(str(user))),
            reply_markup=keyboards.start_registration,
        )
    
    if user.status == 'registration-enter-name':
        await message.answer(text=settings.TEXT_ENTER_NAME.format(user=user))
    
    if user.status == 'registration-enter-surname':
        await message.answer(text=settings.TEXT_ENTER_SURNAME.format(user=user))

    if user.status == 'registration-enter-additional-info':
        await message.answer(text=settings.TEXT_ENTER_ADDITIONAL_INFO.format(user=user))

    if user.status == 'registration-send_data':
        await message.answer(
            text=settings.TEXT_REGISTRATION_END.format(user=user),
            reply_markup=keyboards.send_registration_data,
        )
    
    if user.status == 'registration-moderation':
        await message.answer(text=settings.TEXT_PROCESSING_REGISTRATION.format(user=user))
    
    if user.status == 'registration-moderation-confirmed':
        await message.answer(text=settings.TEXT_REGISTRATION_CONFIRMED)


@router.message(Command(commands=['send_santa']))
async def send_santa(message: Message) -> None:
    user = await get_or_create_user(message.from_user)
    if not user.confirmed or not user.secret_user_id:
        return

    user.status = 'send-santa'
    await user.save(update_fields=['status'])

    await message.bot.send_message(
        chat_id=user.tg_id,
        text=settings.TEXT_MESSAGE_TO_SANTA,
    )


@router.message(Command(commands=['send_recipient']))
async def send_recipient(message: Message) -> None:
    user = await get_or_create_user(message.from_user)
    if not user.confirmed or not user.secret_user_id:
        return

    user.status = 'send-recipient'
    await user.save(update_fields=['status'])

    await message.bot.send_message(
        chat_id=user.tg_id,
        text=settings.TEXT_MESSAGE_TO_RECIPIENT,
    )


@router.message(Command(commands=['cancel']))
async def cancel_command(message: Message) -> None:
    user = await get_or_create_user(message.from_user)
    if not user.confirmed or not user.secret_user_id:
        return

    user.status = ''
    await user.save(update_fields=['status'])

    await message.bot.send_message(
        chat_id=user.tg_id,
        text=settings.TEXT_CANCEL,
    )


@router.message(Command(commands=['id']))
async def chat_id(message: Message) -> None:
    await message.answer(text=f'ID чата: <code>{message.chat.id}</code>\nID пользователя: <code>{message.from_user.id}</code>')


@router.message(F.text == settings.TEXT_START_REGISTRATION)
async def start_registration(message: Message) -> None:
    user = await get_or_create_user(message.from_user)
    
    if not settings.REGISTRATION_START_DATE <= datetime.now() <= settings.REGISTRATION_END_DATE:
        await message.answer(text=settings.TEXT_REGISTRATION_CLOSED)
        return
    
    if not user.name:
        user.status = 'registration-enter-name'
        await user.save()
        await message.answer(text=settings.TEXT_ENTER_NAME)


@router.message(F.text == settings.TEXT_CANCEL_REGISTRATION)
async def cancel_registration(message: Message) -> None:
    user = await get_or_create_user(message.from_user)
    
    if not settings.REGISTRATION_START_DATE <= datetime.now() <= settings.REGISTRATION_END_DATE:
        await message.answer(text=settings.TEXT_REGISTRATION_CLOSED)
        return
    
    if user.name and user.surname and user.additional_info and user.status == 'registration-send_data' and not user.confirmed:
        await user.delete()
        await message.answer(text=settings.TEXT_REGISTRATION_CANCELLED)


@router.message(F.text == settings.TEXT_SEND_REGISTRATION_DATA)
async def process_registration(message: Message) -> None:
    user = await get_or_create_user(message.from_user)
    
    if not settings.REGISTRATION_START_DATE <= datetime.now() <= settings.REGISTRATION_END_DATE:
        await message.answer(text=settings.TEXT_REGISTRATION_CLOSED)
        return
    
    if user.name and user.surname and user.additional_info and user.status == 'registration-send_data' and not user.confirmed:
        await message.answer(text=settings.TEXT_PROCESSING_REGISTRATION)
        admin_group_message = await message.bot.send_message(
            chat_id=settings.ADMIN_GROUP_ID,
            text=f'{settings.TEXT_MODERATION_NEW_USER}\n{settings.TEXT_MODERATION_USER_DATA}'.format(user=user),
            reply_markup=await keyboards.create_confirm_reject_registration(user_id=user.id),
        )
        user.status = 'registration-moderation'
        await user.save()

        await message.bot.pin_chat_message(
            chat_id=settings.ADMIN_GROUP_ID,
            message_id=admin_group_message.message_id,
            disable_notification=True,
        )


async def relay_message(message: Message, user: User) -> None:
    if not message.text:
        await message.answer(text='Пришлите текстовое сообщение или используйте /cancel.')
        return

    if user.status == 'send-santa':
        targets = await User.filter(confirmed=True, secret_user_id=user.id).limit(2)
        template = settings.TEXT_MESSAGE_FROM_RECIPIENT
    else:
        targets = await User.filter(confirmed=True, id=user.secret_user_id)
        template = settings.TEXT_MESSAGE_FROM_SANTA

    # A simultaneous block can cancel the draft while we are looking up the pair.
    claimed = await User.filter(id=user.id, confirmed=True, status=user.status).update(status='')
    if not claimed:
        await message.answer(text='Отправка отменена. Выберите команду заново.')
        return
    if len(targets) != 1 or targets[0].id == user.id:
        await message.answer(text=PAIR_UNAVAILABLE)
        return

    target = targets[0]
    text = template.format(message=message.text)
    try:
        await message.bot.send_message(chat_id=target.tg_id, text=text, parse_mode=None)
    except (TelegramAPIError, OSError) as error:
        if is_blocked_error(error):
            await handle_block(message.bot, target.tg_id)
            await message.answer(text='Сообщение не доставлено. После смены пары отправьте его заново.')
        else:
            logger.warning('Delivery to %s failed: %s', target.id, error)
            await message.answer(text='Не удалось подтвердить доставку. Повторите команду позже.')
        return

    await ModelMessage.create(from_user=user, to_user=target, text=text)
    await message.answer(text=settings.TEXT_MESSAGE_SENT_SUCCESS)


@router.message()
async def main_message(message: Message) -> None:
    user = await get_or_create_user(message.from_user)

    if user.status in ('send-santa', 'send-recipient'):
        await relay_message(message, user)
        return

    if user.secret_user_id:
        await show_recipient(message, user)
        return

    if not settings.REGISTRATION_START_DATE <= datetime.now() <= settings.REGISTRATION_END_DATE:
        await message.answer(text=settings.TEXT_REGISTRATION_CLOSED)
        return

    if not user.name and user.status == 'registration-enter-name':
        user.name = message.text.title()
        user.status = 'registration-enter-surname'
        await user.save()
        await message.answer(text=settings.TEXT_ENTER_SURNAME.format(user=user))
        return

    if user.name and not user.surname and user.status == 'registration-enter-surname':
        user.surname = message.text.title()
        user.status = 'registration-enter-additional-info'
        await user.save()
        await message.answer(text=settings.TEXT_ENTER_ADDITIONAL_INFO.format(user=user))
        return

    if user.name and user.surname and not user.additional_info and user.status == 'registration-enter-additional-info':
        user.additional_info = message.text.upper()
        user.status = 'registration-send_data'
        await user.save()
        await message.answer(
            text=settings.TEXT_REGISTRATION_END.format(user=user),
            reply_markup=keyboards.send_registration_data,
        )
        return
