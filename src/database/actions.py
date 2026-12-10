from aiogram.types import User as TgUser
from database.models import User
from tortoise import Tortoise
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


@atomic()
async def reassign_blocked(tg_id: int) -> tuple[User, User] | None:
    # Lock in the same order even if two neighbouring participants block at once.
    players = await User.filter(
        confirmed=True, secret_user_id__not_isnull=True,
    ).order_by('id').select_for_update()
    blocked = next((user for user in players if user.tg_id == tg_id), None)
    if blocked is None:  # No draw yet, or the same block was already processed.
        return None

    by_id = {user.id: user for user in players}
    by_recipient = {user.secret_user_id: user for user in players}
    if by_id.keys() != by_recipient.keys():
        raise AssignmentError('В распределении уже есть разрыв или повтор.')
    santa = by_recipient[blocked.id]
    recipient = by_id[blocked.secret_user_id]
    if len({santa.id, blocked.id, recipient.id}) != 3:
        raise AssignmentError('Замена приведёт к назначению участника самому себе.')

    # Older databases cascade deletes into message history. Keep the inactive row.
    await User.filter(id=blocked.id).update(confirmed=False, secret_user_id=None, status='blocked')
    santa.secret_user_id = recipient.id
    await santa.save(update_fields=['secret_user_id'])
    # Cancel only drafts addressed to the participant who left.
    await User.filter(id=santa.id, status='send-recipient').update(status='')
    await User.filter(id=recipient.id, status='send-santa').update(status='')
    return santa, recipient
