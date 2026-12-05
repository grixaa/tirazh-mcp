from contextlib import closing
from datetime import datetime, timezone

from ..core.models import Conversation
from .database import connect
from .payments import ensure_payment_table


def _open_database():
    connection = connect()
    connection.execute("""CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY, revision INTEGER NOT NULL, state TEXT NOT NULL
    )""")
    connection.execute("""CREATE TABLE IF NOT EXISTS conversation_owners (
        order_id TEXT PRIMARY KEY, owner_key TEXT NOT NULL, created_at TEXT
    )""")
    connection.execute("CREATE INDEX IF NOT EXISTS conversation_owners_key ON conversation_owners (owner_key)")
    return connection


def create_conversation(order_id: str, conversation: Conversation, owner_key: str | None = None) -> None:
    with closing(_open_database()) as database, database:
        database.execute(
            "INSERT INTO conversations (id, revision, state) VALUES (?, 0, ?)",
            (order_id, conversation.model_dump_json()),
        )
        if owner_key:
            database.execute(
                "INSERT INTO conversation_owners (order_id, owner_key, created_at) VALUES (?, ?, ?)",
                (order_id, owner_key, datetime.now(timezone.utc).isoformat()),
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


def get_conversation_owner(order_id: str) -> str | None:
    with closing(_open_database()) as database:
        row = database.execute("SELECT owner_key FROM conversation_owners WHERE order_id = ?", (order_id,)).fetchone()
    return row["owner_key"] if row else None


def remember_conversation(order_id: str, owner_key: str) -> bool:
    with closing(_open_database()) as database, database:
        database.execute(
            """INSERT OR IGNORE INTO conversation_owners (order_id, owner_key)
            SELECT id, ? FROM conversations WHERE id = ?""", (owner_key, order_id),
        )
        row = database.execute("SELECT owner_key FROM conversation_owners WHERE order_id = ?", (order_id,)).fetchone()
    return bool(row and row["owner_key"] == owner_key)


def list_history(owner_key: str, before: int | None, limit: int) -> list[dict]:
    with closing(_open_database()) as database:
        ensure_payment_table(database)
        rows = database.execute(
            """SELECT owned.rowid AS position, owned.order_id, owned.created_at, conversations.state,
                      payments.status AS payment_status, payments.amount_rub
            FROM conversation_owners AS owned
            JOIN conversations ON conversations.id = owned.order_id
            LEFT JOIN payments ON payments.order_id = owned.order_id
            WHERE owned.owner_key = ? AND (? IS NULL OR owned.rowid < ?)
              AND (json_array_length(json_extract(conversations.state, '$.messages')) > 0 OR payments.order_id IS NOT NULL)
            ORDER BY owned.rowid DESC LIMIT ?""", (owner_key, before, before, limit),
        ).fetchall()
    history = []
    for row in rows:
        conversation = Conversation.model_validate_json(row["state"])
        offer = next((item for item in conversation.offers if item.id == conversation.selected), None)
        history.append({
            "position": row["position"], "id": row["order_id"], "created_at": row["created_at"],
            "catalog": conversation.catalog, "product": offer.product_title if offer else None,
            "quantity": offer.quantity if offer else conversation.details.quantity,
            "amount_rub": row["amount_rub"] if row["amount_rub"] is not None else (offer.price_rub if offer else None),
            "status": row["payment_status"] or ("selected" if offer else "draft"),
        })
    return history
