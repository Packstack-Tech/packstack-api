import logging

from models.base import Item

logger = logging.getLogger(__name__)


def keep_own_items(session, user_id: int, rows: list, already_there=()) -> list:
    """The payload rows whose `item_id` the user may put in a pack or kit.

    Packs and kits return whole Item rows, so holding someone else's item id
    would be enough to read their gear, prices included.

    Rows for other people's items, and for ids that don't exist, are dropped
    rather than refused: clients resend the whole list on every save, treat an
    error as retryable and show nothing, so refusing would lose the user's
    other edits. Dropping both the same way also doesn't reveal which ids exist.

    `already_there` are ids the pack or kit holds now. Those stay, so a save
    never removes something from a list that predates this check.
    """
    already_there = set(already_there)
    unknown = {row.item_id for row in rows} - already_there
    if not unknown:
        return rows
    owned = {r[0] for r in session.query(Item.id).filter(
        Item.id.in_(unknown), Item.user_id == user_id)}
    dropped = unknown - owned
    if not dropped:
        return rows
    logger.warning("User %s: dropped %d item id(s) they don't own", user_id, len(dropped))
    return [row for row in rows if row.item_id not in dropped]
