from aiogram.types import User as TgUser
from database.models import User
from tortoise import Tortoise
from tortoise.exceptions import DoesNotExist
from tortoise.transactions import atomic
from settings import DB_URL


async def init_db() -> None:
    await Tortoise.init(
        db_url=DB_URL,
        modules={'models': ['database.models']}
    )
    await Tortoise.generate_schemas()


async def shutdown_db() -> None:
    await Tortoise.close_connections()


async def get_or_create_user(from_user: TgUser) -> User:
    user, _ = await User.get_or_create(
        defaults={
            'tg_username': from_user.username,
            'tg_first_name': from_user.first_name,
            'tg_last_name': from_user.last_name,
            'tg_id': from_user.id,
        },
        tg_id=from_user.id,
    )
    
    return user


class AssignmentError(Exception):
    """The draw cannot safely be reconnected without an organizer."""


def _replacement_pair(players: list[User], departing: User) -> tuple[User, User]:
    by_id = {user.id: user for user in players}
    by_recipient = {user.secret_user_id: user for user in players}
    if by_id.keys() != by_recipient.keys() or departing.id not in by_id:
        raise AssignmentError('В распределении уже есть разрыв или повтор.')
    santa = by_recipient[departing.id]
    recipient = by_id[departing.secret_user_id]
    if len({santa.id, departing.id, recipient.id}) != 3:
        raise AssignmentError('Замена приведёт к назначению участника самому себе.')
    return santa, recipient


async def _reconnect_pair(santa: User, recipient: User) -> None:
    santa.secret_user_id = recipient.id
    await santa.save(update_fields=['secret_user_id'])
    # Cancel only drafts addressed to the participant who left.
    await User.filter(id=santa.id, status='send-recipient').update(status='')
    await User.filter(id=recipient.id, status='send-santa').update(status='')


@atomic()
async def delete_user(tg_id: int) -> tuple[User, User] | None:
    """Delete a participant and return their reconnected pair, if assigned."""
    # Use the same lock order as automatic reassignment on a block.
    users = await User.all().order_by('id').select_for_update()
    user = next((user for user in users if user.tg_id == tg_id), None)
    if user is None:
        raise DoesNotExist('Пользователь не найден')

    pair = None
    if user.secret_user_id is not None or any(other.secret_user_id == user.id for other in users):
        players = [other for other in users if other.confirmed and other.secret_user_id is not None]
        pair = _replacement_pair(players, user)
        await _reconnect_pair(*pair)

    await user.delete()
    return pair


@atomic()
async def reassign_blocked(tg_id: int) -> tuple[User, User] | None:
    # Lock in the same order even if two neighbouring participants block at once.
    players = await User.filter(
        confirmed=True, secret_user_id__not_isnull=True,
    ).order_by('id').select_for_update()
    blocked = next((user for user in players if user.tg_id == tg_id), None)
    if blocked is None:  # No draw yet, or the same block was already processed.
        return None

    santa, recipient = _replacement_pair(players, blocked)

    # Older databases cascade deletes into message history. Keep the inactive row.
    await User.filter(id=blocked.id).update(confirmed=False, secret_user_id=None, status='blocked')
    await _reconnect_pair(santa, recipient)
    return santa, recipient
