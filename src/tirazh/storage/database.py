import sqlite3
from pathlib import Path


DATABASE = Path.cwd() / "tirazh.sqlite3"


def connect() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE)
    connection.row_factory = sqlite3.Row
    return connection
