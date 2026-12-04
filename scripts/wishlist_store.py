"""Versioned SQLite storage for the wishlist domain; no network or transport."""

from contextlib import contextmanager
import json
import secrets
import sqlite3


MULTI_OFFER_SCHEMA = 10
PRICE_WATCH_SCHEMA = 11
RESTOCK_WATCH_SCHEMA = 12
OFFER_SEARCH_SCHEMA = 13

# Execute statements individually: executescript can commit an open transaction.
MIGRATIONS = ((
    "CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE entries (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        state TEXT NOT NULL CHECK (state IN ('active', 'paused', 'purchased')),
        classification TEXT NOT NULL CHECK (classification IN ('complete', 'needs_details')),
        label TEXT, purpose TEXT CHECK (purpose IN ('self', 'gift')),
        purchase_mode TEXT CHECK (purchase_mode IN ('once', 'recurring')),
        recipient TEXT, note TEXT, paused_until TEXT,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE (entry_id, owner_id),
        CHECK ((state = 'paused') = (paused_until IS NOT NULL)))""",
    "CREATE INDEX entries_owner_sequence ON entries (owner_id, sequence)",
    """CREATE TABLE offers (
        offer_id TEXT PRIMARY KEY, entry_id TEXT NOT NULL UNIQUE, owner_id TEXT NOT NULL,
        url TEXT NOT NULL, shop_host TEXT NOT NULL, url_sha256 TEXT NOT NULL,
        collection_status TEXT NOT NULL CHECK (collection_status IN
            ('pending', 'ok', 'blocked', 'unsupported', 'failed', 'stale')),
        collection_generation INTEGER NOT NULL CHECK (collection_generation >= 1),
        last_observed_at TEXT,
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id))""",
    """CREATE TABLE receipts (
        request_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, response TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE events (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id TEXT NOT NULL, entry_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
        operation TEXT NOT NULL, entry_version INTEGER NOT NULL, occurred_at TEXT NOT NULL,
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id),
        FOREIGN KEY (request_id) REFERENCES receipts (request_id) DEFERRABLE INITIALLY DEFERRED)""",
    """CREATE TABLE purchases (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id TEXT NOT NULL, entry_id TEXT NOT NULL, request_id TEXT NOT NULL UNIQUE,
        purchased_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id),
        FOREIGN KEY (request_id) REFERENCES receipts (request_id) DEFERRABLE INITIALLY DEFERRED)""",
), (
    """CREATE TABLE telegram_receipts (
        request_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, response TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE clarifications (
        token TEXT PRIMARY KEY, owner_id TEXT NOT NULL, chat_id TEXT NOT NULL,
        entry_id TEXT NOT NULL, entry_version INTEGER NOT NULL,
        expires_at TEXT NOT NULL, UNIQUE (owner_id, chat_id, entry_id),
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id))""",
), (
    """CREATE TABLE language_sessions (
        owner_id TEXT NOT NULL, chat_id TEXT NOT NULL, version INTEGER NOT NULL,
        state TEXT NOT NULL, expires_at TEXT NOT NULL, PRIMARY KEY (owner_id, chat_id))""",
    """CREATE TABLE language_runs (
        request_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, chat_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, attempt_id TEXT NOT NULL, session_version INTEGER NOT NULL,
        prepared TEXT NOT NULL, expires_at TEXT NOT NULL, status TEXT NOT NULL)""",
    """CREATE TABLE language_attempts (
        attempt_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, created_at TEXT NOT NULL,
        result TEXT NOT NULL, usage TEXT,
        FOREIGN KEY (request_id) REFERENCES language_runs (request_id))""",
), (
    "ALTER TABLE entries ADD COLUMN removed_at TEXT",
), (
    "ALTER TABLE offers ADD COLUMN next_collection_at TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE offers ADD COLUMN last_attempt_at TEXT",
    "ALTER TABLE offers ADD COLUMN collection_reason TEXT",
    "ALTER TABLE offers ADD COLUMN last_http_status INTEGER",
    """CREATE TABLE collection_jobs (
        job_id TEXT PRIMARY KEY, claim_id TEXT NOT NULL UNIQUE, attempt_id TEXT NOT NULL,
        offer_id TEXT NOT NULL, generation INTEGER NOT NULL, entry_version INTEGER NOT NULL,
        url_sha256 TEXT NOT NULL, adapter TEXT NOT NULL,
        started_at TEXT NOT NULL, expires_at TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('running', 'completed', 'expired', 'discarded')),
        completed_at TEXT, result_sha256 TEXT, result TEXT,
        FOREIGN KEY (offer_id) REFERENCES offers (offer_id))""",
    "CREATE UNIQUE INDEX collection_running ON collection_jobs (offer_id) WHERE status = 'running'",
    "CREATE UNIQUE INDEX collection_singleton ON collection_jobs ((1)) WHERE status = 'running'",
    """CREATE TABLE observations (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL UNIQUE,
        offer_id TEXT NOT NULL, observed_at TEXT NOT NULL, adapter TEXT NOT NULL,
        price TEXT NOT NULL, currency TEXT NOT NULL, availability TEXT NOT NULL,
        name TEXT NOT NULL, sku TEXT NOT NULL, conditions_verification TEXT NOT NULL,
        FOREIGN KEY (job_id) REFERENCES collection_jobs (job_id),
        FOREIGN KEY (offer_id) REFERENCES offers (offer_id))""",
    "CREATE INDEX observations_offer ON observations (offer_id, sequence)",
    "CREATE TABLE collection_hosts (shop_host TEXT PRIMARY KEY, retry_at TEXT NOT NULL)",
    """CREATE TABLE schedule_events (sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        entry_id TEXT NOT NULL, entry_version INTEGER NOT NULL, operation TEXT NOT NULL,
        occurred_at TEXT NOT NULL, FOREIGN KEY (entry_id) REFERENCES entries (entry_id))""",
), (
    "ALTER TABLE entries ADD COLUMN category TEXT NOT NULL DEFAULT 'uncategorized' CHECK (category IN ('uncategorized','home','personal_care','gifts'))",
    "ALTER TABLE entries ADD COLUMN notifications_muted_until TEXT",
    "ALTER TABLE entries ADD COLUMN lifecycle_revision INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE purchases ADD COLUMN unit_price INTEGER CHECK (unit_price IS NULL OR unit_price BETWEEN 0 AND 9999999999)",
    "ALTER TABLE purchases ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1 CHECK (quantity BETWEEN 1 AND 9999)",
    "ALTER TABLE purchases ADD COLUMN purchase_date TEXT",
    "ALTER TABLE purchases ADD COLUMN reference_price INTEGER",
    "ALTER TABLE purchases ADD COLUMN previous_state TEXT",
    "ALTER TABLE purchases ADD COLUMN previous_muted_until TEXT",
    "ALTER TABLE purchases ADD COLUMN lifecycle_revision INTEGER",
    "ALTER TABLE purchases ADD COLUMN voided_at TEXT",
    "ALTER TABLE purchases ADD COLUMN corrected_at TEXT",
    "CREATE INDEX observations_offer_date ON observations (offer_id, observed_at)",
), (
    "ALTER TABLE purchases ADD COLUMN category TEXT NOT NULL DEFAULT 'uncategorized' CHECK (category IN ('uncategorized','home','personal_care','gifts'))",
    "CREATE INDEX purchases_owner_entry ON purchases (owner_id, entry_id, sequence)",
), (
    "ALTER TABLE entries RENAME COLUMN category TO category_v7",
    "ALTER TABLE entries ADD COLUMN category TEXT NOT NULL DEFAULT 'uncategorized' "
    "CHECK (category IN ('uncategorized','home','personal_care','gifts','kitchen','clothing'))",
    "UPDATE entries SET category = category_v7",
    "ALTER TABLE entries DROP COLUMN category_v7",
    "ALTER TABLE purchases RENAME COLUMN category TO category_v7",
    "ALTER TABLE purchases ADD COLUMN category TEXT NOT NULL DEFAULT 'uncategorized' "
    "CHECK (category IN ('uncategorized','home','personal_care','gifts','kitchen','clothing'))",
    "UPDATE purchases SET category = category_v7",
    "ALTER TABLE purchases DROP COLUMN category_v7",
), (
    "ALTER TABLE entries RENAME COLUMN category TO category_v8",
    "ALTER TABLE entries ADD COLUMN category TEXT NOT NULL DEFAULT 'uncategorized' "
    "CHECK (category IN ('uncategorized','home','personal_care','gifts','kitchen','clothing','fitness'))",
    "UPDATE entries SET category = category_v8",
    "ALTER TABLE entries DROP COLUMN category_v8",
    "ALTER TABLE purchases RENAME COLUMN category TO category_v8",
    "ALTER TABLE purchases ADD COLUMN category TEXT NOT NULL DEFAULT 'uncategorized' "
    "CHECK (category IN ('uncategorized','home','personal_care','gifts','kitchen','clothing','fitness'))",
    "UPDATE purchases SET category = category_v8",
    "ALTER TABLE purchases DROP COLUMN category_v8",
), (
    """CREATE TABLE offers_v10 (
        offer_id TEXT PRIMARY KEY, entry_id TEXT NOT NULL, owner_id TEXT NOT NULL,
        url TEXT NOT NULL, shop_host TEXT NOT NULL, url_sha256 TEXT NOT NULL,
        collection_status TEXT NOT NULL CHECK (collection_status IN
            ('pending', 'ok', 'blocked', 'unsupported', 'failed', 'stale')),
        collection_generation INTEGER NOT NULL CHECK (collection_generation >= 1),
        last_observed_at TEXT, next_collection_at TEXT NOT NULL DEFAULT '',
        last_attempt_at TEXT, collection_reason TEXT, last_http_status INTEGER,
        is_primary INTEGER NOT NULL DEFAULT 1 CHECK (is_primary IN (0, 1)),
        disabled_at TEXT CHECK (disabled_at IS NULL OR is_primary = 0),
        UNIQUE (entry_id, owner_id, url_sha256),
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id))""",
    """INSERT INTO offers_v10 (
        offer_id, entry_id, owner_id, url, shop_host, url_sha256, collection_status,
        collection_generation, last_observed_at, next_collection_at, last_attempt_at,
        collection_reason, last_http_status)
        SELECT offer_id, entry_id, owner_id, url, shop_host, url_sha256, collection_status,
        collection_generation, last_observed_at, next_collection_at, last_attempt_at,
        collection_reason, last_http_status FROM offers""",
    "DROP TABLE offers",
    "ALTER TABLE offers_v10 RENAME TO offers",
    "CREATE UNIQUE INDEX offers_primary ON offers (entry_id, owner_id) WHERE is_primary = 1",
    """CREATE UNIQUE INDEX offers_active_shop ON offers (entry_id, owner_id, shop_host)
        WHERE disabled_at IS NULL""",
), (
    """CREATE TABLE price_watches (
        entry_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
        target_cents INTEGER NOT NULL CHECK (target_cents BETWEEN 1 AND 9999999999),
        armed INTEGER NOT NULL CHECK (armed IN (0,1)),
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id))""",
    """CREATE TABLE price_alerts (
        id INTEGER PRIMARY KEY, entry_id TEXT NOT NULL, owner_id TEXT NOT NULL,
        observed_at TEXT NOT NULL, label TEXT NOT NULL, shop TEXT NOT NULL,
        price_cents INTEGER NOT NULL, target_cents INTEGER NOT NULL, read_at TEXT,
        telegram_state TEXT NOT NULL DEFAULT 'pending' CHECK (telegram_state IN
            ('pending','sending','sent','failed','uncertain')),
        telegram_after TEXT NOT NULL, telegram_attempt TEXT,
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id))""",
    "CREATE INDEX price_alerts_owner ON price_alerts (owner_id, id DESC)",
    "CREATE INDEX price_alerts_unread ON price_alerts (owner_id) WHERE read_at IS NULL",
    "CREATE INDEX price_alerts_telegram ON price_alerts (owner_id, telegram_state, id)",
), (
    """CREATE TABLE restock_watches (
        entry_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id))""",
    """CREATE TABLE restock_waiting (
        offer_id TEXT PRIMARY KEY REFERENCES offers (offer_id))""",
    """CREATE TABLE price_alerts_v12 (
        id INTEGER PRIMARY KEY, entry_id TEXT NOT NULL, owner_id TEXT NOT NULL,
        observed_at TEXT NOT NULL, label TEXT NOT NULL, shop TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'price', price_cents INTEGER, target_cents INTEGER, read_at TEXT,
        telegram_state TEXT NOT NULL DEFAULT 'pending' CHECK (telegram_state IN
            ('pending','sending','sent','failed','uncertain')),
        telegram_after TEXT NOT NULL, telegram_attempt TEXT,
        CHECK ((kind='price' AND price_cents IS NOT NULL AND target_cents IS NOT NULL)
            OR (kind='restock' AND price_cents IS NULL AND target_cents IS NULL)),
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id))""",
    """INSERT INTO price_alerts_v12 (id,entry_id,owner_id,observed_at,label,shop,price_cents,target_cents,
        read_at,telegram_state,telegram_after,telegram_attempt)
        SELECT id,entry_id,owner_id,observed_at,label,shop,price_cents,target_cents,
        read_at,telegram_state,telegram_after,telegram_attempt FROM price_alerts""",
    "DROP TABLE price_alerts",
    "ALTER TABLE price_alerts_v12 RENAME TO price_alerts",
    "CREATE INDEX price_alerts_owner ON price_alerts (owner_id, id DESC)",
    "CREATE INDEX price_alerts_unread ON price_alerts (owner_id) WHERE read_at IS NULL",
    "CREATE INDEX price_alerts_telegram ON price_alerts (owner_id, telegram_state, id)",
), (
    "ALTER TABLE offers ADD COLUMN verified_gtin TEXT",
    """CREATE INDEX offers_verified_gtin ON offers (owner_id, verified_gtin)
        WHERE disabled_at IS NULL AND verified_gtin IS NOT NULL""",
    """CREATE TABLE offer_search_jobs (
        entry_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, next_attempt_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0, token TEXT, entry_version INTEGER, source_sku TEXT, result TEXT,
        FOREIGN KEY (entry_id, owner_id) REFERENCES entries (entry_id, owner_id))""",
    """CREATE INDEX offer_search_pending ON offer_search_jobs (owner_id, next_attempt_at)
        WHERE result IS NULL""",
), (
    "ALTER TABLE price_alerts ADD COLUMN previous_price_cents INTEGER CHECK (previous_price_cents BETWEEN 0 AND 9999999999)",
    "ALTER TABLE restock_watches ADD COLUMN pending INTEGER NOT NULL DEFAULT 0 CHECK (pending IN (0,1))",
    # Older watches left per-shop markers behind when stock returned during a mute.
    """DELETE FROM restock_waiting WHERE offer_id IN (
        SELECT o.offer_id FROM offers o JOIN metadata m ON m.key='collection_availability:' || o.offer_id
        WHERE json_extract(m.value,'$.availability') IN ('in_stock','limited'))""",
))


class Store:
    def __init__(self, path, *, bot_id, owner_id, timezone):
        self.db = sqlite3.connect(path, timeout=1, isolation_level=None,
                                  autocommit=sqlite3.LEGACY_TRANSACTION_CONTROL)
        self.db.row_factory = sqlite3.Row
        try:
            self.multiple_offers = len(MIGRATIONS) >= MULTI_OFFER_SCHEMA
            self.price_watch = len(MIGRATIONS) >= PRICE_WATCH_SCHEMA
            self.restock_watch = len(MIGRATIONS) >= RESTOCK_WATCH_SCHEMA
            self.offer_search = len(MIGRATIONS) >= OFFER_SEARCH_SCHEMA
            initial_version = self.db.execute("PRAGMA user_version").fetchone()[0]
            rebuild = self.multiple_offers and initial_version < MULTI_OFFER_SCHEMA
            # Rebuild the parent table without deleting or rebinding its dependent rows.
            # SQLite requires changing foreign_keys before opening the transaction.
            self.db.execute("PRAGMA foreign_keys = " + ("OFF" if rebuild else "ON"))
            self.db.execute("PRAGMA synchronous = FULL")
            with self.transaction() as db:
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if version > len(MIGRATIONS):
                    raise ValueError("Unsupported wishlist database version")
                if version == 0 and self.db.execute(
                        "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchone():
                    raise ValueError("Not an empty wishlist database")
                for index in range(version, len(MIGRATIONS)):
                    for statement in MIGRATIONS[index]:
                        db.execute(statement)
                    db.execute(f"PRAGMA user_version = {index + 1}")
                if rebuild and db.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("Wishlist migration violates a foreign key")
                binding = json.dumps([bot_id, owner_id, timezone], separators=(",", ":"))
                row = self.db.execute("SELECT value FROM metadata WHERE key = 'binding'").fetchone()
                if row is None:
                    self.db.executemany("INSERT INTO metadata VALUES (?, ?)", (
                        ("binding", binding), ("cursor_key", secrets.token_hex(32))))
                elif row[0] != binding:
                    raise ValueError("Wishlist database identity or timezone mismatch")
                self.cursor_key = bytes.fromhex(self.db.execute(
                    "SELECT value FROM metadata WHERE key = 'cursor_key'").fetchone()[0])
            if rebuild:
                self.db.execute("PRAGMA foreign_keys = ON")
        except BaseException:
            self.close()
            raise

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def close(self):
        self.db.close()
