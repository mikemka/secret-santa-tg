import asyncio
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError
from aiogram.filters import CommandObject
from aiogram.methods import SendMessage
from aiogram.types import ChatMemberUpdated, Message as TelegramMessage
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
with patch.dict(os.environ, dotenv_values(ROOT / '.env.example')):
    os.environ.update(ADMIN_GROUP_ID='-100', DB_URL='sqlite://:memory:')
    import settings
    from database.actions import AssignmentError, delete_user, init_db, reassign_blocked, shutdown_db
    from database.models import Message, User
    from handlers import admin_messages, assignments, messages


def delivery_error(kind=TelegramForbiddenError, description='Forbidden: bot was blocked by the user'):
    return kind(method=SendMessage(chat_id=102, text='test'), message=description)


class AssignmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await init_db()
        self.addAsyncCleanup(shutdown_db)
        for uid, target in [(1, 2), (2, 3), (3, 4), (4, 1)]:
            await User.create(
                id=uid, tg_id=100 + uid, tg_first_name=f'User{uid}', name=f'Name{uid}',
                confirmed=True, secret_user_id=target, status='',
            )
        self.bot = SimpleNamespace(send_message=AsyncMock())

    async def links(self):
        return dict(await User.filter(confirmed=True).values_list('id', 'secret_user_id'))

    async def relay(self, uid, status):
        await User.filter(id=uid).update(status=status)
        msg = SimpleNamespace(bot=self.bot, answer=AsyncMock(), text='hello')
        await messages.relay_message(msg, await User.get(id=uid))
        return msg

    async def check_block(self, uid, status):
        self.bot.send_message.side_effect = [delivery_error(), None, None, None]
        msg = await self.relay(uid, status)
        self.assertEqual(await self.links(), {1: 3, 3: 4, 4: 1})
        self.assertEqual((await User.get(id=uid)).status, '')
        self.assertEqual(await Message.all().count(), 0)
        self.assertNotEqual(msg.answer.await_args.kwargs['text'], settings.TEXT_MESSAGE_SENT_SUCCESS)
        calls = [call.kwargs for call in self.bot.send_message.await_args_list]
        self.assertEqual([call['chat_id'] for call in calls], [102, 101, 103, settings.ADMIN_GROUP_ID])
        self.assertIn('Name3', calls[1]['text'])
        self.assertNotIn('Name1', calls[2]['text'])
        self.assertNotIn('hello', str(calls[1:]))

    async def test_blocked_santa(self):
        await self.check_block(3, 'send-santa')

    async def test_blocked_recipient(self):
        await self.check_block(1, 'send-recipient')

    async def test_temporary_and_other_telegram_errors_keep_all_pairs(self):
        initial = await self.links()
        with self.assertLogs(messages.logger, 'WARNING'):
            for error in (
                ConnectionResetError(), delivery_error(TelegramNetworkError, 'timeout'),
                delivery_error(TelegramBadRequest, 'message is too long'),
                delivery_error(TelegramForbiddenError, 'bot cannot initiate conversation with a user'),
            ):
                self.bot.send_message.side_effect = error
                msg = await self.relay(1, 'send-recipient')
                self.assertEqual(await self.links(), initial)
                self.assertNotEqual(msg.answer.await_args.kwargs['text'], settings.TEXT_MESSAGE_SENT_SUCCESS)
        self.assertEqual(await Message.all().count(), 0)

    async def test_event_filters_unblock_and_group_and_handles_private_block(self):
        bot_user = dict(id=555, is_bot=True, first_name='Bot')
        for chat_type, status in [('private', 'member'), ('group', 'kicked'), ('private', 'kicked')]:
            update = ChatMemberUpdated.model_validate({
                'chat': {'id': 102, 'type': chat_type}, 'date': 1,
                'from': {'id': 102, 'is_bot': False, 'first_name': 'User2'},
                'old_chat_member': {'status': 'member', 'user': bot_user},
                'new_chat_member': {'status': status, 'user': bot_user, 'until_date': 0},
            })
            await assignments.router.propagate_event('my_chat_member', update, bot=self.bot)
            if chat_type != 'private' or status != 'kicked':
                self.bot.send_message.assert_not_awaited()
        self.assertEqual(await self.links(), {1: 3, 3: 4, 4: 1})
        self.assertEqual(self.bot.send_message.await_count, 3)

    async def test_duplicate_block_preserves_history_and_cancels_only_affected_drafts(self):
        await Message.create(from_user_id=1, to_user_id=2, text='old')
        await User.filter(id=1).update(status='send-recipient')
        await User.filter(id__in=[3, 4]).update(status='send-santa')
        await asyncio.gather(*(assignments.handle_block(self.bot, 102) for _ in range(2)))
        self.assertEqual(self.bot.send_message.await_count, 3)
        self.assertEqual((await Message.get()).to_user_id, 2)
        self.assertEqual(await User.all().order_by('id').values_list('status', flat=True),
                         ['', 'blocked', '', 'send-santa'])
        self.assertIsNone((await User.get(id=2)).secret_user_id)

    async def test_failure_after_exclusion_rolls_back(self):
        initial = await self.links()
        with patch.object(User, 'save', side_effect=RuntimeError('write failed')):
            with self.assertRaises(RuntimeError):
                await reassign_blocked(102)
        self.assertEqual(await self.links(), initial)

    async def test_unreachable_santa_does_not_undo_reassignment_or_skip_other_notices(self):
        self.bot.send_message.side_effect = [ConnectionResetError(), None, None]
        with self.assertLogs(assignments.logger, 'ERROR'):
            await assignments.handle_block(self.bot, 102)
        self.assertEqual(await self.links(), {1: 3, 3: 4, 4: 1})
        calls = self.bot.send_message.await_args_list
        self.assertEqual(calls[1].kwargs['chat_id'], 103)
        self.assertIn('Не удалось уведомить Санту', calls[2].kwargs['text'])

    async def test_start_event_does_not_remove_users_on_network_error(self):
        await User.all().update(secret_user_id=None)
        self.bot.send_message.side_effect = ConnectionResetError()
        await admin_messages.start_event(SimpleNamespace(bot=self.bot, answer=AsyncMock()))
        self.assertEqual(await self.links(), {1: None, 2: None, 3: None, 4: None})

    async def test_missing_santa_does_not_create_message(self):
        await User.filter(id=2).delete()
        msg = await self.relay(3, 'send-santa')
        msg.answer.assert_awaited_once_with(text=messages.PAIR_UNAVAILABLE)
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(await Message.all().count(), 0)

    async def test_no_self_assignment_or_guessing_on_broken_draw(self):
        await User.filter(id=2).update(secret_user_id=1)
        for target in (3, 1):
            await User.filter(id=4).update(secret_user_id=target)
            before = await self.links()
            with self.assertRaises(AssignmentError):
                await reassign_blocked(102)
            self.assertEqual(await self.links(), before)

    async def test_delivery_after_reassignment(self):
        await reassign_blocked(102)
        for uid, status, target in [(1, 'send-recipient', 3), (3, 'send-santa', 1)]:
            msg = await self.relay(uid, status)
            self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'], 100 + target)
            msg.answer.assert_awaited_once_with(text=settings.TEXT_MESSAGE_SENT_SUCCESS)
        self.assertEqual(await Message.all().order_by('id').values_list('from_user_id', 'to_user_id'),
                         [(1, 3), (3, 1)])

    async def delete_command(self, args='102'):
        msg = SimpleNamespace(bot=self.bot, answer=AsyncMock())
        await admin_messages.del_user(msg, CommandObject(prefix='/', command='del_user', args=args))
        return msg

    async def test_delete_before_draw_reports_removal_without_reassignment(self):
        await User.all().update(secret_user_id=None)
        msg = await self.delete_command()
        self.assertIsNone(await User.get_or_none(tg_id=102))
        self.assertEqual(await self.links(), {1: None, 3: None, 4: None})
        self.bot.send_message.assert_not_awaited()
        msg.answer.assert_awaited_once()
        self.assertIn('102 удалён', msg.answer.await_args.args[0])
        self.assertIn('переназначение не требовалось', msg.answer.await_args.args[0])

    async def test_delete_after_draw_reconnects_notifies_and_reports(self):
        await User.filter(id=1).update(status='send-recipient')
        await User.filter(id__in=[3, 4]).update(status='send-santa')
        msg = await self.delete_command(' 102 ')
        self.assertIsNone(await User.get_or_none(tg_id=102))
        self.assertEqual(await self.links(), {1: 3, 3: 4, 4: 1})
        self.assertEqual(await User.all().order_by('id').values_list('status', flat=True),
                         ['', '', 'send-santa'])
        calls = [call.kwargs for call in self.bot.send_message.await_args_list]
        self.assertEqual([call['chat_id'] for call in calls], [101, 103])
        self.assertIn('Name3', calls[0]['text'])
        self.assertNotIn('Name1', calls[1]['text'])
        self.assertNotIn('101', calls[1]['text'])
        msg.answer.assert_awaited_once()
        self.assertIn('102 удалён', msg.answer.await_args.args[0])
        self.assertIn('101 → 103', msg.answer.await_args.args[0])

    async def test_delete_unassigned_user_during_draw_preserves_pairs(self):
        initial = await self.links()
        await User.create(tg_id=105, tg_first_name='Unassigned', confirmed=True)
        msg = await self.delete_command('105')
        self.assertIsNone(await User.get_or_none(tg_id=105))
        self.assertEqual(await self.links(), initial)
        self.bot.send_message.assert_not_awaited()
        self.assertIn('переназначение не требовалось', msg.answer.await_args.args[0])

    async def test_delete_invalid_or_missing_user_preserves_pairs(self):
        initial = await self.links()
        for args in (None, '', 'abc', '101 102', '-1', '0', '²', str(2**63)):
            with self.subTest(args=args):
                msg = await self.delete_command(args)
                msg.answer.assert_awaited_once_with('<code>/del_user [tg_id]</code>')
        msg = await self.delete_command('999')
        msg.answer.assert_awaited_once_with('Пользователь не найден')
        self.assertEqual(await self.links(), initial)
        self.bot.send_message.assert_not_awaited()

    async def test_delete_last_pair_is_rejected_without_self_assignment(self):
        await User.filter(id__in=[3, 4]).delete()
        await User.filter(id=2).update(secret_user_id=1)
        msg = await self.delete_command()
        self.assertEqual(await self.links(), {1: 2, 2: 1})
        self.assertIn('не удалён', msg.answer.await_args.args[0])
        self.assertIn('самому себе', msg.answer.await_args.args[0])
        self.bot.send_message.assert_not_awaited()

    async def test_delete_broken_draw_reports_error_without_changes(self):
        for fields in ({'secret_user_id': None}, {'secret_user_id': 999}, {'confirmed': False}):
            with self.subTest(fields=fields):
                await User.filter(id=2).update(confirmed=True, secret_user_id=3)
                await User.filter(id=2).update(**fields)
                initial = await User.all().order_by('id').values()
                msg = await self.delete_command()
                self.assertEqual(await User.all().order_by('id').values(), initial)
                self.assertIn('не удалён', msg.answer.await_args.args[0])
                self.assertIn('разрыв или повтор', msg.answer.await_args.args[0])
        self.bot.send_message.assert_not_awaited()

    async def test_delete_failure_rolls_back_reassignment_and_drafts(self):
        await User.filter(id=1).update(status='send-recipient')
        await User.filter(id=3).update(status='send-santa')
        initial = await User.all().order_by('id').values()
        with patch.object(User, 'delete', side_effect=RuntimeError('delete failed')):
            with self.assertRaises(RuntimeError):
                await delete_user(102)
        self.assertEqual(await User.all().order_by('id').values(), initial)

    async def test_failed_delete_notices_still_report_committed_changes(self):
        self.bot.send_message.side_effect = [delivery_error(), ConnectionResetError()]
        with self.assertLogs(assignments.logger, 'ERROR'):
            msg = await self.delete_command()
        self.assertIsNone(await User.get_or_none(tg_id=102))
        self.assertEqual(await self.links(), {1: 3, 3: 4, 4: 1})
        self.assertEqual(self.bot.send_message.await_count, 2)
        msg.answer.assert_awaited_once()
        report = msg.answer.await_args.args[0]
        self.assertIn('102 удалён', report)
        self.assertIn('101 → 103', report)
        self.assertIn('Не удалось уведомить Санту', report)
        self.assertIn('Не удалось уведомить подопечного', report)

    async def test_delete_command_only_runs_and_confirms_in_admin_chat(self):
        for chat_id in (101, -999, settings.ADMIN_GROUP_ID):
            message = TelegramMessage.model_validate({
                'message_id': 1, 'date': 1, 'text': '/del_user 102',
                'chat': {'id': chat_id, 'type': 'private' if chat_id > 0 else 'supergroup'},
                'from': {'id': 101, 'is_bot': False, 'first_name': 'Admin'},
                'entities': [{'type': 'bot_command', 'offset': 0, 'length': 9}],
            }).as_(self.bot)
            with patch.object(TelegramMessage, 'answer', new_callable=AsyncMock) as answer:
                await admin_messages.router.propagate_event('message', message, bot=self.bot)
                if chat_id != settings.ADMIN_GROUP_ID:
                    answer.assert_not_awaited()
                    self.bot.send_message.assert_not_awaited()
                    self.assertIsNotNone(await User.get_or_none(tg_id=102))
                else:
                    answer.assert_awaited_once()
                    self.assertIn('102 удалён', answer.await_args.args[0])
        self.assertIsNone(await User.get_or_none(tg_id=102))

    async def test_delivery_after_delete_and_repeated_command(self):
        await self.delete_command()
        msg = await self.delete_command()
        msg.answer.assert_awaited_once_with('Пользователь не найден')
        self.assertEqual(self.bot.send_message.await_count, 2)
        for uid, status, target in [(1, 'send-recipient', 3), (3, 'send-santa', 1)]:
            msg = await self.relay(uid, status)
            self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'], 100 + target)
            msg.answer.assert_awaited_once_with(text=settings.TEXT_MESSAGE_SENT_SUCCESS)
        self.assertEqual(await Message.all().order_by('id').values_list('from_user_id', 'to_user_id'),
                         [(1, 3), (3, 1)])
