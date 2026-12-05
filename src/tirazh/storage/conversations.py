from contextlib import closing

from ..core.models import Conversation
from .database import connect


def _open_database():
    connection = connect()
    connection.execute("""CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY, revision INTEGER NOT NULL, state TEXT NOT NULL
    )""")
    return connection


def create_conversation(order_id: str, conversation: Conversation) -> None:
    with closing(_open_database()) as database, database:
        database.execute(
            "INSERT INTO conversations (id, revision, state) VALUES (?, 0, ?)",
            (order_id, conversation.model_dump_json()),
        )


def load_conversation(order_id: str) -> tuple[Conversation, int] | None:
    with closing(_open_database()) as database:
        row = database.execute("SELECT state, revision FROM conversations WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        return None
    return Conversation.model_validate_json(row["state"]), row["revision"]


def save_conversation(order_id: str, revision: int, conversation: Conversation, *, require_unpaid: bool = False) -> bool:
    query = "UPDATE conversations SET state = ?, revision = revision + 1 WHERE id = ? AND revision = ?"
    if require_unpaid:
        query += """ AND NOT EXISTS (
            SELECT 1 FROM payments WHERE order_id = conversations.id AND status != 'receipt_rejected'
        )"""
    with closing(_open_database()) as database, database:
        updated = database.execute(
            query, (conversation.model_dump_json(), order_id, revision),
        ).rowcount
    return updated == 1
