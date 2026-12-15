"""Idempotent in-place schema upgrades for existing SQLite databases.

`Base.metadata.create_all()` only creates missing tables; it never alters
existing ones. This module adds columns introduced after the initial schema.
Runs at every startup; each step is a no-op if the column already exists.
"""

import secrets
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import Engine


def _columns(conn, table: str) -> set[str]:
    return {row[1] for row in conn.exec_driver_sql(f"PRAGMA table_info({table})")}


def upgrade(engine: Engine) -> None:
    with engine.begin() as conn:
        # events: public guest-link token + settlement timestamp
        event_cols = _columns(conn, "events")
        if "public_token" not in event_cols:
            conn.exec_driver_sql(
                "ALTER TABLE events ADD COLUMN public_token VARCHAR(64)"
            )
            rows = conn.exec_driver_sql("SELECT id FROM events").fetchall()
            for (event_id,) in rows:
                conn.exec_driver_sql(
                    "UPDATE events SET public_token = ? WHERE id = ?",
                    (secrets.token_urlsafe(24), event_id),
                )
            conn.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_events_public_token "
                "ON events (public_token)"
            )
        if "settled_at" not in event_cols:
            conn.exec_driver_sql("ALTER TABLE events ADD COLUMN settled_at DATETIME")

        # events: frozen budgets + extra-event flag; backfill budgets by
        # spreading the subscription totals over its non-cancelled events
        if "abo_budget" not in event_cols:
            conn.exec_driver_sql(
                "ALTER TABLE events ADD COLUMN abo_budget NUMERIC(8,2) "
                "NOT NULL DEFAULT 0"
            )
            conn.exec_driver_sql(
                "ALTER TABLE events ADD COLUMN normal_budget NUMERIC(8,2) "
                "NOT NULL DEFAULT 0"
            )
            conn.exec_driver_sql(
                "ALTER TABLE events ADD COLUMN is_extra BOOLEAN "
                "NOT NULL DEFAULT 0"
            )
            subs = conn.exec_driver_sql(
                "SELECT id, abo_price, default_price FROM subscriptions"
            ).fetchall()
            for sub_id, abo_price, default_price in subs:
                (n,) = conn.exec_driver_sql(
                    "SELECT COUNT(*) FROM events "
                    "WHERE subscription_id = ? AND is_cancelled = 0",
                    (sub_id,),
                ).fetchone()
                if not n:
                    continue
                # * 1.0 forces REAL division (SQLite would divide integers)
                conn.exec_driver_sql(
                    "UPDATE events SET abo_budget = ROUND(? * 1.0 / ?, 2), "
                    "normal_budget = ROUND(? * 1.0 / ?, 2) "
                    "WHERE subscription_id = ? AND is_cancelled = 0",
                    (abo_price, n, default_price, n, sub_id),
                )

        # subscriptions + events: minimum participants for events to happen
        sub_cols = _columns(conn, "subscriptions")
        if "min_participants" not in sub_cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN min_participants INTEGER "
                "NOT NULL DEFAULT 4"
            )
        if "min_participants" not in event_cols:
            conn.exec_driver_sql(
                "ALTER TABLE events ADD COLUMN min_participants INTEGER "
                "NOT NULL DEFAULT 4"
            )
            conn.exec_driver_sql(
                "UPDATE events SET min_participants = ("
                "SELECT min_participants FROM subscriptions "
                "WHERE subscriptions.id = events.subscription_id)"
            )

        # subscriptions: Abo-wide guest link + booking window
        if "guest_token" not in sub_cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN guest_token VARCHAR(64)"
            )
            rows = conn.exec_driver_sql("SELECT id FROM subscriptions").fetchall()
            for (sub_id,) in rows:
                conn.exec_driver_sql(
                    "UPDATE subscriptions SET guest_token = ? WHERE id = ?",
                    (secrets.token_urlsafe(24), sub_id),
                )
            conn.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_subscriptions_guest_token "
                "ON subscriptions (guest_token)"
            )
        if "guest_days_ahead" not in sub_cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN guest_days_ahead INTEGER "
                "NOT NULL DEFAULT 5"
            )

        # subscriptions: rolling booking release for members
        if "release_mode" not in sub_cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN release_mode VARCHAR(10) "
                "NOT NULL DEFAULT 'all'"
            )
        if "release_days_ahead" not in sub_cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN release_days_ahead INTEGER "
                "NOT NULL DEFAULT 14"
            )

        # subscriptions: automatic vs. manually triggered payment mails
        if "payment_mail_mode" not in sub_cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN payment_mail_mode "
                "VARCHAR(10) NOT NULL DEFAULT 'auto'"
            )
        if "last_payment_request_at" not in sub_cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN last_payment_request_at "
                "DATETIME"
            )

        # members: super-member flag
        member_cols = _columns(conn, "members")
        if "is_super" not in member_cols:
            conn.exec_driver_sql(
                "ALTER TABLE members ADD COLUMN is_super BOOLEAN "
                "NOT NULL DEFAULT 0"
            )

        # subscriptions: cancellation deadlines in hours (formerly days)
        if "cancel_hours_free" not in sub_cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN cancel_hours_free INTEGER "
                "NOT NULL DEFAULT 48"
            )
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN cancel_hours_approval "
                "INTEGER NOT NULL DEFAULT 0"
            )
            if "cancel_days_free" in sub_cols:
                # Übernahme aus der kurzlebigen Tage-Variante
                conn.exec_driver_sql(
                    "UPDATE subscriptions SET "
                    "cancel_hours_free = cancel_days_free * 24, "
                    "cancel_hours_approval = cancel_days_approval * 24"
                )

        # events: reminder flag; bookings: cancellation request
        if "reminder_sent" not in event_cols:
            conn.exec_driver_sql(
                "ALTER TABLE events ADD COLUMN reminder_sent BOOLEAN "
                "NOT NULL DEFAULT 0"
            )
        booking_cols = _columns(conn, "bookings")
        if "cancel_requested_at" not in booking_cols:
            conn.exec_driver_sql(
                "ALTER TABLE bookings ADD COLUMN cancel_requested_at DATETIME"
            )

        # payout mode + member paypal (Vorstreck-Modell)
        if "payout_mode" not in sub_cols:
            conn.exec_driver_sql(
                "ALTER TABLE subscriptions ADD COLUMN payout_mode VARCHAR(10) "
                "NOT NULL DEFAULT 'central'"
            )
        if "paypal_address" not in member_cols:
            conn.exec_driver_sql(
                "ALTER TABLE members ADD COLUMN paypal_address VARCHAR(200) "
                "DEFAULT ''"
            )
        if "paypal_link" not in member_cols:
            conn.exec_driver_sql(
                "ALTER TABLE members ADD COLUMN paypal_link VARCHAR(200) "
                "NOT NULL DEFAULT ''"
            )
        if "release_days_ahead" not in member_cols:
            conn.exec_driver_sql(
                "ALTER TABLE members ADD COLUMN release_days_ahead INTEGER"
            )

        # sessions: admin MFA flag (existing admin sessions = unverified)
        session_cols = _columns(conn, "sessions")
        if session_cols and "mfa_verified" not in session_cols:
            conn.exec_driver_sql(
                "ALTER TABLE sessions ADD COLUMN mfa_verified BOOLEAN "
                "NOT NULL DEFAULT 0"
            )

        # login_tokens: 6-digit code (table may predate the column)
        lt_cols = _columns(conn, "login_tokens")
        if lt_cols and "code" not in lt_cols:
            conn.exec_driver_sql(
                "ALTER TABLE login_tokens ADD COLUMN code VARCHAR(6) "
                "NOT NULL DEFAULT ''"
            )
        if lt_cols and "attempts" not in lt_cols:
            conn.exec_driver_sql(
                "ALTER TABLE login_tokens ADD COLUMN attempts INTEGER "
                "NOT NULL DEFAULT 0"
            )

        # door codes: per season (subscription) and per event
        for table in ("subscriptions", "events"):
            if "door_code" not in _columns(conn, table):
                conn.exec_driver_sql(
                    f"ALTER TABLE {table} ADD COLUMN door_code VARCHAR(50) "
                    "NOT NULL DEFAULT ''"
                )

        # persons: secret of the personal iCal feed (created lazily)
        if "calendar_token" not in _columns(conn, "persons"):
            conn.exec_driver_sql(
                "ALTER TABLE persons ADD COLUMN calendar_token VARCHAR(64)"
            )
            conn.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_persons_calendar_token "
                "ON persons (calendar_token)"
            )

        # persons: retention clock survives deletion of the last Abo
        if "last_season_end" not in _columns(conn, "persons"):
            conn.exec_driver_sql(
                "ALTER TABLE persons ADD COLUMN last_season_end DATE"
            )

        # persons directory: one-time backfill from existing members
        (persons_count,) = conn.exec_driver_sql(
            "SELECT COUNT(*) FROM persons"
        ).fetchone()
        if persons_count == 0:
            rows = conn.exec_driver_sql(
                "SELECT email, name, COALESCE(paypal_address, '') "
                "FROM members ORDER BY created_at"
            ).fetchall()
            latest = {email: (name, paypal) for email, name, paypal in rows}
            import uuid as _uuid_mod

            for email, (name, paypal) in latest.items():
                conn.exec_driver_sql(
                    "INSERT INTO persons (id, email, name, paypal_address, "
                    "created_at) VALUES (?, ?, ?, ?, datetime('now'))",
                    (_uuid_mod.uuid4().hex[:12], email, name, paypal),
                )

        # guest_bookings: "Bezahlt"-Tracking mit Gegenbuchung
        gb_cols = _columns(conn, "guest_bookings")
        if gb_cols and "paid_at" not in gb_cols:
            conn.exec_driver_sql(
                "ALTER TABLE guest_bookings ADD COLUMN paid_at DATETIME"
            )
        if gb_cols and "paid_amount" not in gb_cols:
            conn.exec_driver_sql(
                "ALTER TABLE guest_bookings ADD COLUMN paid_amount DECIMAL(10, 2)"
            )
        if gb_cols and "paid_member_id" not in gb_cols:
            conn.exec_driver_sql(
                "ALTER TABLE guest_bookings ADD COLUMN paid_member_id "
                "VARCHAR(12) REFERENCES members(id)"
            )

        # guest_bookings: confirmation by a super member (existing = confirmed)
        if gb_cols and "confirmed_at" not in gb_cols:
            conn.exec_driver_sql(
                "ALTER TABLE guest_bookings ADD COLUMN confirmed_at DATETIME"
            )
            conn.exec_driver_sql(
                "UPDATE guest_bookings SET confirmed_at = "
                "COALESCE(created_at, datetime('now'))"
            )

        # payments: ledger type + optional event reference
        payment_cols = _columns(conn, "payments")
        if "type" not in payment_cols:
            conn.exec_driver_sql(
                "ALTER TABLE payments ADD COLUMN type VARCHAR(20) "
                "NOT NULL DEFAULT 'deposit'"
            )
        if "event_id" not in payment_cols:
            conn.exec_driver_sql(
                "ALTER TABLE payments ADD COLUMN event_id VARCHAR(12) "
                "REFERENCES events(id)"
            )

        # Indexes on hot lookup columns (create_all only indexes new tables)
        for name, table, column in (
            ("ix_payments_member_id", "payments", "member_id"),
            ("ix_payments_event_id", "payments", "event_id"),
            ("ix_guest_bookings_event_id", "guest_bookings", "event_id"),
            ("ix_members_email", "members", "email"),
        ):
            conn.exec_driver_sql(
                f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})"
            )

        # E-Mail-Adressen einheitlich klein schreiben (Login vergleicht
        # normalisiert). Zeilen, die dabei mit einer anderen kollidieren
        # würden, bleiben unverändert — der Login findet sie trotzdem.
        conn.exec_driver_sql(
            "UPDATE members SET email = lower(trim(email)) "
            "WHERE email != lower(trim(email)) AND NOT EXISTS ("
            "SELECT 1 FROM members m2 WHERE m2.subscription_id = "
            "members.subscription_id AND m2.id != members.id "
            "AND m2.email = lower(trim(members.email)))"
        )
        conn.exec_driver_sql(
            "UPDATE persons SET email = lower(trim(email)) "
            "WHERE email != lower(trim(email)) AND NOT EXISTS ("
            "SELECT 1 FROM persons p2 WHERE p2.id != persons.id "
            "AND p2.email = lower(trim(persons.email)))"
        )

        # events: Anteile bei der Abrechnung einfrieren. Bereits
        # abgerechnete Termine bekommen die Werte der aktuellen Belegung
        # (wie services.event_shares sie bisher live berechnet hat).
        if "settled_participants" not in event_cols:
            conn.exec_driver_sql(
                "ALTER TABLE events ADD COLUMN settled_participants INTEGER"
            )
            conn.exec_driver_sql(
                "ALTER TABLE events ADD COLUMN settled_member_share DECIMAL(10, 2)"
            )
            conn.exec_driver_sql(
                "ALTER TABLE events ADD COLUMN settled_guest_share DECIMAL(10, 2)"
            )
            _freeze_settled_shares(conn)


def _share(budget, participants: int) -> str:
    """Wie services.per_person_share (ROUND_HALF_UP auf Cent)."""
    if participants <= 0:
        return "0.00"
    value = Decimal(str(budget or 0)) / participants
    return str(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _freeze_settled_shares(conn) -> None:
    rows = conn.exec_driver_sql(
        "SELECT e.id, e.abo_budget, e.normal_budget, "
        "(SELECT COALESCE(SUM(b.guest_count + 1), 0) FROM bookings b "
        " WHERE b.event_id = e.id) + "
        "(SELECT COALESCE(SUM(g.count), 0) FROM guest_bookings g "
        " WHERE g.event_id = e.id) "
        "FROM events e WHERE e.settled_at IS NOT NULL"
    ).fetchall()
    for event_id, abo_budget, normal_budget, participants in rows:
        conn.exec_driver_sql(
            "UPDATE events SET settled_participants = ?, "
            "settled_member_share = ?, settled_guest_share = ? WHERE id = ?",
            (
                int(participants),
                _share(abo_budget, int(participants)),
                _share(normal_budget, int(participants)),
                event_id,
            ),
        )
