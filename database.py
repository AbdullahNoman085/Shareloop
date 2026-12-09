"""Open SQLite connections and upgrade databases from the starter project."""

# Review lead: Noman. See TEAM.md for work areas and AI assistance.

import sqlite3
from pathlib import Path

from flask import current_app, g


def get_db():
    """Share one database connection during the current request."""
    if "db" not in g:
        connection = sqlite3.connect(current_app.config["DATABASE"], timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        g.db = connection
    return g.db


def close_db(_error):
    """Release the connection when Flask finishes with the request."""
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()


def get_item(item_id):
    """Return the listing and the username of the person who posted it."""
    return (
        get_db()
        .execute(
            """
            SELECT i.*,
                   u.username AS owner_name,
                   u.id AS owner_account_id,
                   u.is_suspended AS owner_suspended,

                (SELECT AVG(stars)
                 FROM ratings
                 WHERE reviewee_id = i.owner_id) AS owner_rating,

                (SELECT COUNT(*)
                 FROM ratings
                 WHERE reviewee_id = i.owner_id) AS owner_rating_count
            FROM items AS i
            LEFT JOIN users AS u ON u.id = i.owner_id
            WHERE i.id = ?
        """,
            (item_id,),
        )
        .fetchone()
    )


def init_app(app):
    """Create missing tables and add account columns to older listings."""
    app.teardown_appcontext(close_db)
    schema = Path(__file__).with_name("schema.sql")

    with app.app_context():
        db = get_db()
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(schema.read_text(encoding="utf-8"))

        # CREATE TABLE IF NOT EXISTS leaves an older items table intact.
        # Check its columns before adding anything so restarts are safe.
        with db:
            db.execute("BEGIN IMMEDIATE")
            # Retire all old activation challenges without changing account ownership or roles.
            db.execute("DELETE FROM account_tokens WHERE purpose = 'verify'")
            db.execute("DELETE FROM email_verifications")
            upgrade_listing_columns(db)
            upgrade_account_columns(db)
            close_earlier_loan_requests(db)
            import_earlier_transactions(db)


def upgrade_listing_columns(db):
    """Add missing listing fields and retain unknown dates on earlier posts."""
    columns = {row["name"] for row in db.execute("PRAGMA table_info(items)")}
    if "owner_id" not in columns:
        db.execute("ALTER TABLE items ADD COLUMN owner_id INTEGER REFERENCES users(id)")
    if "borrower_id" not in columns:
        db.execute(
            "ALTER TABLE items ADD COLUMN borrower_id INTEGER REFERENCES users(id)"
        )
    if "lending_conditions" not in columns:
        db.execute("""
                ALTER TABLE items ADD COLUMN lending_conditions TEXT NOT NULL DEFAULT '' CHECK (length(lending_conditions) <= 1000)
            """)
    if "is_archived" not in columns:
        db.execute(
            "ALTER TABLE items ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0"
        )
    if "revision" not in columns:
        db.execute("ALTER TABLE items ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
    if "is_removed" not in columns:
        db.execute("ALTER TABLE items ADD COLUMN is_removed INTEGER NOT NULL DEFAULT 0")
    if "moderation_reason" not in columns:
        db.execute(
            "ALTER TABLE items ADD COLUMN moderation_reason TEXT NOT NULL DEFAULT ''"
        )

    if "created_at" not in columns:
        db.execute("ALTER TABLE items ADD COLUMN created_at TEXT")
    # Existing posts keep an unknown original date. New posts get server time.
    db.execute("""
                   CREATE TRIGGER IF NOT EXISTS timestamp_new_item AFTER
                   INSERT ON items WHEN NEW.created_at IS NULL BEGIN
                   UPDATE items
                   SET created_at = CURRENT_TIMESTAMP
                   WHERE id = NEW.id; END
               """)


def upgrade_account_columns(db):
    """Add account and transaction fields required by existing installations."""
    user_columns = {row["name"] for row in db.execute("PRAGMA table_info(users)")}
    if "bio" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN bio TEXT NOT NULL DEFAULT ''")
    for name, definition in (
        ("email", "TEXT COLLATE NOCASE"),
        ("email_verified", "INTEGER NOT NULL DEFAULT 0"),
        ("is_admin", "INTEGER NOT NULL DEFAULT 0"),
        ("is_suspended", "INTEGER NOT NULL DEFAULT 0"),
        ("session_version", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in user_columns:
            db.execute(f"ALTER TABLE users ADD COLUMN {name} {definition}")
    db.execute("""
                   CREATE UNIQUE INDEX IF NOT EXISTS unique_account_email ON users(email)
                   WHERE email IS NOT NULL
               """)
    transaction_columns = {
        row["name"] for row in db.execute("PRAGMA table_info(transactions)")
    }
    for name in ("return_requested", "member_confirmed"):
        if name not in transaction_columns:
            db.execute(
                f"ALTER TABLE transactions ADD COLUMN {name} INTEGER NOT NULL DEFAULT 0"
            )


def close_earlier_loan_requests(db):
    """Retain earlier pending requests as cancelled so users can agree new terms."""
    # Old pending loan requests need the new negotiated agreement flow.
    # Preserve the old request and make space for a fresh proposal.
    legacy_pending = db.execute("""
                                    SELECT id
                                    FROM transactions
                                    WHERE kind = 'loan'
                                        AND state = 'pending'
                                        AND NOT EXISTS
                                            (SELECT 1
                                             FROM loan_agreements
                                             WHERE transaction_id = transactions.id)
                                """).fetchall()
    for row in legacy_pending:
        db.execute(
            """
                       INSERT INTO loan_events (transaction_id, action, detail)
                       VALUES (?, 'Earlier request closed', 'Please start a conversation and agree new loan terms.')
                   """,
            (row["id"],),
        )
        db.execute(
            "UPDATE transactions SET state = 'cancelled' WHERE id = ?", (row["id"],)
        )


def import_earlier_transactions(db):
    """Import known earlier sales and loans once without inventing old dates."""
    # Earlier versions saved the accepted offer and the current borrower.
    # Import those known records once. Their confirmation times are unknown.
    db.execute("""
            INSERT INTO transactions (item_id, owner_id, member_id, kind, price_pence, offer_id, item_name, lending_conditions, item_revision, state)
            SELECT i.id,
                   i.owner_id,
                   o.buyer_id,
                   'sale',
                   o.price_pence,
                   o.id,
                   i.name,
                   '',
                   i.revision,
                   'completed'
            FROM offers AS o
            JOIN items AS i ON i.id = o.item_id
            WHERE o.status = 'accepted'
                AND i.status = 'sold'
                AND i.owner_id IS NOT NULL
                AND i.owner_id <> o.buyer_id
                AND NOT EXISTS
                    (SELECT 1
                     FROM transactions
                     WHERE item_id = i.id
                         AND kind = 'sale')
        """)
    db.execute("""
            INSERT INTO transactions (item_id, owner_id, member_id, kind, item_name, lending_conditions, item_revision, state)
            SELECT i.id,
                   i.owner_id,
                   i.borrower_id,
                   'loan',
                   i.name,
                   i.lending_conditions,
                   i.revision,
                   'active'
            FROM items AS i
            WHERE i.status = 'borrowed'
                AND i.owner_id IS NOT NULL
                AND NOT EXISTS
                    (SELECT 1
                     FROM loan_agreements a
                     JOIN transactions t ON t.id = a.transaction_id
                     WHERE a.exchange_item_id = i.id
                         AND t.state = 'active')
                AND i.borrower_id IS NOT NULL
                AND i.owner_id <> i.borrower_id
                AND NOT EXISTS
                    (SELECT 1
                     FROM transactions
                     WHERE item_id = i.id
                         AND kind = 'loan'
                         AND state = 'active')
        """)
