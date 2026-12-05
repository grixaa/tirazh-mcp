import sqlite3
from contextlib import closing
from .database import connect


def ensure_payment_table(connection: sqlite3.Connection) -> None:
    connection.execute("""CREATE TABLE IF NOT EXISTS payments (
        order_id TEXT PRIMARY KEY, amount_rub INTEGER NOT NULL, status TEXT NOT NULL,
        payment_id TEXT, url TEXT
    )""")


def _open_database():
    connection = connect()
    ensure_payment_table(connection)
    return connection


def reserve_payment(order_id: str, amount_rub: int, revision: int) -> tuple[bool, sqlite3.Row | None]:
    with closing(_open_database()) as database, database:
        claimed = database.execute(
            """INSERT INTO payments (order_id, amount_rub, status, payment_id, url)
            SELECT id, ?, 'creating', NULL, NULL FROM conversations WHERE id = ? AND revision = ?
            ON CONFLICT(order_id) DO UPDATE SET status = 'creating', amount_rub = excluded.amount_rub
            WHERE payments.status = 'receipt_rejected' AND payments.payment_id IS NULL""",
            (amount_rub, order_id, revision),
        ).rowcount
        previous = None if claimed else database.execute(
            "SELECT * FROM payments WHERE order_id = ?", (order_id,),
        ).fetchone()
    return bool(claimed), previous


def mark_receipt_rejected(order_id: str) -> None:
    with closing(_open_database()) as database, database:
        database.execute(
            "UPDATE payments SET status = 'receipt_rejected' WHERE order_id = ? AND status = 'creating'",
            (order_id,),
        )


def save_payment(order_id: str, payment_id: str, status: str, url: str | None) -> sqlite3.Row:
    with closing(_open_database()) as database, database:
        database.execute(
            """UPDATE payments
            SET status = CASE WHEN status IN ('succeeded', 'canceled') THEN status ELSE ? END,
                payment_id = ?, url = COALESCE(?, url)
            WHERE order_id = ? AND (payment_id IS NULL OR payment_id = ?)""",
            (status, payment_id, url, order_id, payment_id),
        )
        payment = database.execute("SELECT * FROM payments WHERE order_id = ?", (order_id,)).fetchone()
        if not payment or payment["payment_id"] != payment_id:
            raise ValueError("К заказу уже привязан другой платёж.")
        return payment


def load_payment(order_id: str) -> sqlite3.Row | None:
    with closing(_open_database()) as database:
        return database.execute("SELECT * FROM payments WHERE order_id = ?", (order_id,)).fetchone()


def update_status(order_id: str, status: str) -> str:
    with closing(_open_database()) as database, database:
        database.execute(
            "UPDATE payments SET status = ? WHERE order_id = ? AND status NOT IN ('succeeded', 'canceled')",
            (status, order_id),
        )
        return database.execute("SELECT status FROM payments WHERE order_id = ?", (order_id,)).fetchone()[0]
