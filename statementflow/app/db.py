# SPDX-License-Identifier: MIT
"""SQLite storage: schema and connection helpers.

Only two tables are persisted (brief §6); users, accounts, bank profiles and
rules are config, loaded from YAML, not DB rows. Money is stored as INTEGER
minor units (pence) -- never a float -- so sums are exact.

The DB file lives under the state dir and is gitignored; it drops straight into
the existing Restic backup set (brief §6, §11).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

#: Bump when the persisted shape changes; a fresh DB is stamped with this. The
#: schema is ABI once real history sits behind it -- migrate, do not silently
#: reinterpret (same discipline as glowbridge's state schema).
SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS imports (
    id                  INTEGER PRIMARY KEY,
    uploaded_by_user_id TEXT    NOT NULL,   -- Tailscale identity, audit only
    uploaded_at         TEXT    NOT NULL,   -- ISO-8601 UTC
    bank_profile        TEXT    NOT NULL,
    source_hash         TEXT    NOT NULL,   -- hash of the raw upload, for idempotency
    row_count           INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS transactions (
    id                INTEGER PRIMARY KEY,
    import_id         INTEGER NOT NULL REFERENCES imports(id),
    account_id        TEXT    NOT NULL,
    owner             TEXT    NOT NULL,     -- a user id or 'joint', from the account
    date              TEXT    NOT NULL,     -- ISO-8601 date
    tx_time           TEXT,                 -- HH:MM:SS when the bank supplies it, else NULL
    seq               INTEGER NOT NULL,     -- same-day ordering (brief §5a)
    amount_signed     INTEGER NOT NULL,     -- minor units (pence); credit +, debit -
    balance_after     INTEGER,              -- minor units, when the profile maps it
    description_raw   TEXT    NOT NULL,
    description_norm  TEXT    NOT NULL,
    payee_norm        TEXT    NOT NULL,     -- merchant token; what "remember payee" learns on
    dedup_hash        TEXT    NOT NULL,     -- hash(account_id, stable source id)
    category          TEXT    NOT NULL,
    category_hint     TEXT,                 -- the bank's own category, a rules hint (brief §7)
    tx_type           TEXT,                 -- the bank's transaction type (profile.type_column)
    is_card           INTEGER NOT NULL DEFAULT 0,  -- a card payment: never paired as a transfer
    counter_account_id TEXT,                -- set on both legs of a paired transfer
    reviewed          INTEGER NOT NULL DEFAULT 0
);

-- Overlapping re-uploads are idempotent: the same statement line hashes the
-- same, so a unique dedup_hash makes re-import a no-op (brief §6).
CREATE UNIQUE INDEX IF NOT EXISTS ix_transactions_dedup
    ON transactions(dedup_hash);

CREATE INDEX IF NOT EXISTS ix_transactions_account_date
    ON transactions(account_id, date, seq);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def connect(db_path: Path | str) -> sqlite3.Connection:
    """Open (creating parent dirs as needed) a SQLite connection with sane
    pragmas. Foreign keys are off by default in SQLite; turn them on."""
    path = Path(db_path)
    if path.parent != Path(""):
        path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: FastAPI runs sync dependencies and the request
    # handler on different threadpool threads, so a per-request connection is
    # legitimately touched from more than one thread (never concurrently). The
    # connection is not shared across requests, so this is safe.
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring an existing database up to the current schema. Each step is
    idempotent, so this runs on every start."""
    cols = _columns(conn, "transactions")
    if "tx_type" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN tx_type TEXT")
    if "is_card" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN is_card INTEGER NOT NULL DEFAULT 0")
        backfill_card_flags(conn)


def backfill_card_flags(conn: sqlite3.Connection) -> int:
    """For rows stored before ``tx_type`` existed: where a bank's type column is
    also its category-hint column (NatWest), the type is already stored as the
    hint, so fill ``tx_type`` and ``is_card`` from it. Other banks' rows fill in
    when their statement is uploaded again (see ``insert_transaction_if_new``).
    Returns the number of rows updated."""
    from .profiles import PROFILES_DIR, load_profile

    updated = 0
    for name in {r["bank_profile"] for r in conn.execute("SELECT DISTINCT bank_profile FROM imports")}:
        try:
            profile = load_profile(name, PROFILES_DIR)
        except (ValueError, OSError):
            continue
        if not profile.type_column or profile.type_column != profile.category_hint_column:
            continue
        cards = list(profile.card_types) or [""]
        marks = ",".join("?" * len(cards))
        cur = conn.execute(
            "UPDATE transactions SET tx_type = category_hint, "
            f"is_card = CASE WHEN category_hint IN ({marks}) THEN 1 ELSE 0 END "
            "WHERE tx_type IS NULL AND import_id IN "
            "(SELECT id FROM imports WHERE bank_profile = ?)",
            (*cards, name),
        )
        updated += cur.rowcount
    return updated


def init_db(conn: sqlite3.Connection) -> None:
    """Create the schema if absent, migrate an older one, and stamp the schema
    version. Idempotent."""
    conn.executescript(SCHEMA_SQL)
    _migrate(conn)
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('schema_version', ?) "
        "ON CONFLICT(key) DO NOTHING",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()


def record_import(
    conn: sqlite3.Connection,
    *,
    uploaded_by_user_id: str,
    uploaded_at: str,
    bank_profile: str,
    source_hash: str,
    row_count: int,
) -> int:
    """Insert an audit row for one upload and return its id. `uploaded_by` is
    the Tailscale identity that performed the upload -- audit only, never used
    to derive transaction ownership (brief §2.4)."""
    cur = conn.execute(
        "INSERT INTO imports(uploaded_by_user_id, uploaded_at, bank_profile, "
        "source_hash, row_count) VALUES (?, ?, ?, ?, ?)",
        (uploaded_by_user_id, uploaded_at, bank_profile, source_hash, row_count),
    )
    return int(cur.lastrowid)


def insert_transaction_if_new(
    conn: sqlite3.Connection,
    *,
    import_id: int,
    account_id: str,
    owner: str,
    date: str,
    tx_time: str | None,
    seq: int,
    amount_signed: int,
    balance_after: int | None,
    description_raw: str,
    description_norm: str,
    payee_norm: str,
    dedup_hash: str,
    category: str,
    category_hint: str | None,
    tx_type: str | None = None,
    is_card: bool = False,
) -> bool:
    """Insert one transaction, or skip it if its `dedup_hash` already exists.

    Returns True if a row was inserted, False if it was a duplicate. The unique
    index on `dedup_hash` is what makes overlapping re-uploads idempotent
    (brief §6); `INSERT OR IGNORE` turns the conflict into a silent skip whose
    outcome we read from `rowcount`. A duplicate stored before its type was
    recorded gets the type now, so uploading a statement again fills it in.
    """
    cur = conn.execute(
        "INSERT OR IGNORE INTO transactions("
        "import_id, account_id, owner, date, tx_time, seq, amount_signed, "
        "balance_after, description_raw, description_norm, payee_norm, dedup_hash, "
        "category, category_hint, tx_type, is_card) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            import_id, account_id, owner, date, tx_time, seq, amount_signed,
            balance_after, description_raw, description_norm, payee_norm, dedup_hash,
            category, category_hint, tx_type, int(is_card),
        ),
    )
    if cur.rowcount == 1:
        return True
    if tx_type is not None:
        conn.execute(
            "UPDATE transactions SET tx_type = ?, is_card = ? "
            "WHERE dedup_hash = ? AND tx_type IS NULL",
            (tx_type, int(is_card), dedup_hash),
        )
    return False


def apply_classification(
    conn: sqlite3.Connection,
    *,
    txn_id: int,
    category: str,
    counter_account_id: str | None,
) -> None:
    """Write an engine decision onto a transaction. Callers must not pass rows a
    human has already reviewed -- the engine never overwrites a manual verdict."""
    conn.execute(
        "UPDATE transactions SET category = ?, counter_account_id = ? WHERE id = ?",
        (category, counter_account_id, txn_id),
    )


def reviewed_ids(conn: sqlite3.Connection) -> set[int]:
    """Ids of transactions a human has reviewed -- excluded from auto-reclassify."""
    return {
        row["id"]
        for row in conn.execute("SELECT id FROM transactions WHERE reviewed = 1")
    }


def review_queue(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Transactions awaiting a human bucket: still UNCATEGORISED (brief §8)."""
    return conn.execute(
        "SELECT id, account_id, date, seq, amount_signed, description_raw, "
        "description_norm, payee_norm, category_hint FROM transactions "
        "WHERE category = 'uncategorised' ORDER BY date, seq"
    ).fetchall()


def count_matching(conn: sqlite3.Connection, *, match: str, category: str) -> int:
    """How many transactions in ``category`` have ``match`` (normalised) in
    their description -- i.e. what a rule mapping match -> category now covers."""
    return conn.execute(
        "SELECT COUNT(*) FROM transactions "
        "WHERE category = ? AND instr(description_norm, ?) > 0",
        (category, match),
    ).fetchone()[0]


def unreview_matching(conn: sqlite3.Connection, *, match: str, category: str) -> int:
    """Hand reviewed rows in ``category`` whose description contains ``match``
    back to the engine. Used when a learned rule is changed or removed, so the
    row it was remembered from moves with it instead of keeping a mistaken
    bucket. Returns how many rows were released."""
    cur = conn.execute(
        "UPDATE transactions SET reviewed = 0 "
        "WHERE reviewed = 1 AND category = ? AND instr(description_norm, ?) > 0",
        (category, match),
    )
    return cur.rowcount


def set_reviewed_category(
    conn: sqlite3.Connection, *, txn_id: int, category: str
) -> None:
    """Record a human's bucket for a transaction and mark it reviewed."""
    conn.execute(
        "UPDATE transactions SET category = ?, reviewed = 1 WHERE id = ?",
        (category, txn_id),
    )
