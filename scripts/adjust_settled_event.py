"""Teilnehmer eines bereits abgerechneten Termins nachträglich korrigieren.

Entfernt Mitglieder-Buchungen (die Abbuchung wird gelöscht, das Guthaben
gutgeschrieben) und ändert die Gästezahl (+N) von Mitglieder-Buchungen
(die Abbuchung wird mit den eingefrorenen Anteilen neu berechnet). Die
Abrechnung des Termins (Teilnehmerzahl und Anteile) bleibt eingefroren —
deshalb muss die Teilnehmerzahl nach der Korrektur gleich bleiben, sonst
bricht das Skript ab. Es werden keine Mails verschickt.

Ohne --apply wird nur angezeigt, was sich ändern würde.

Im Produktions-Container (als User sportabo, damit .env und DB passen):
    cd /opt/sportabo && runuser -u sportabo -- venv/bin/python scripts/adjust_settled_event.py EVENT_ID --remove MEMBER_ID --guests MEMBER_ID=1
    … dasselbe mit --apply
"""

import argparse
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import services  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.models.models import Booking, Event, Payment  # noqa: E402


def _charge(db, event: Event, booking: Booking) -> Payment:
    rows = (
        db.query(Payment)
        .filter(
            Payment.member_id == booking.member_id,
            Payment.event_id == event.id,
            Payment.type == Payment.TYPE_CHARGE,
        )
        .all()
    )
    if len(rows) != 1:
        raise ValueError(
            f"{booking.member.name}: {len(rows)} Abbuchungen zu diesem Termin "
            "statt genau einer — Abbruch"
        )
    return rows[0]


def adjust(db, event_id: str, remove: list[str], guests: dict[str, int]) -> list[str]:
    """Nimmt die Korrektur in der Session vor (ohne Commit) und liefert die
    Ausgabezeilen. Wirft ValueError, wenn etwas nicht passt."""
    event = db.get(Event, event_id)
    if event is None:
        raise ValueError(f"Termin {event_id} nicht gefunden")
    if not event.settled_at or event.settled_participants is None:
        raise ValueError("Termin ist nicht abgerechnet — dafür ist das Skript nicht gedacht")
    if event.is_cancelled:
        raise ValueError("Termin ist abgesagt")
    both = set(remove) & set(guests)
    if both:
        raise ValueError(f"Mitglied sowohl in --remove als auch in --guests: {', '.join(both)}")
    for member_id, n in guests.items():
        if n < 0:
            raise ValueError(f"Gästezahl für {member_id} ist negativ")

    bookings = {b.member_id: b for b in event.bookings}
    for member_id in [*remove, *guests]:
        if member_id not in bookings:
            raise ValueError(f"Mitglied {member_id} hat keine Buchung für diesen Termin")

    shares = services.event_shares(db, event)
    before = services.count_booked(db, event.id)
    lines = [
        f"Termin {event.date:%d.%m.%Y} ({event.subscription.name}), abgerechnet mit "
        f"{event.settled_participants} Teilnehmern: Mitglied {shares['member_share']:.2f} €, "
        f"Gast {shares['guest_share']:.2f} €"
    ]

    for member_id in remove:
        booking = bookings[member_id]
        member = booking.member
        charge = _charge(db, event, booking)
        old_credit = member.credit
        member.credit += -charge.amount
        lines.append(
            f"  {member.name:<15} entfernen       Abbuchung {charge.amount:>8.2f} → gelöscht   "
            f"Guthaben {old_credit:.2f} → {member.credit:.2f}"
        )
        db.delete(charge)
        db.delete(booking)

    for member_id, n in guests.items():
        booking = bookings[member_id]
        member = booking.member
        charge = _charge(db, event, booking)
        old_amount, old_credit = charge.amount, member.credit
        new_amount = -(shares["member_share"] + n * shares["guest_share"])
        booking.guest_count = n
        charge.amount = new_amount
        charge.note = services.charge_note(event, n)
        member.credit += new_amount - old_amount
        lines.append(
            f"  {member.name:<15} Gäste → {n:<7} Abbuchung {old_amount:>8.2f} → {new_amount:.2f}   "
            f"Guthaben {old_credit:.2f} → {member.credit:.2f}  ({charge.note})"
        )

    db.flush()
    after = services.count_booked(db, event.id)
    if after != event.settled_participants:
        raise ValueError(
            f"Teilnehmerzahl wäre {after} statt der abgerechneten "
            f"{event.settled_participants} — die Anteile würden sich ändern, Abbruch"
        )
    lines.append(f"Teilnehmer vorher {before}, nachher {after}")
    return lines


def _guest_arg(value: str) -> tuple[str, int]:
    member_id, sep, n = value.partition("=")
    if not sep or not member_id or not n.isdigit():
        raise argparse.ArgumentTypeError("Format: MEMBER_ID=N")
    return member_id, int(n)


def main(argv=None, session_factory=SessionLocal) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("event_id")
    parser.add_argument("--remove", action="append", default=[], metavar="MEMBER_ID")
    parser.add_argument("--guests", action="append", default=[], type=_guest_arg, metavar="MEMBER_ID=N")
    parser.add_argument("--apply", action="store_true", help="wirklich ändern")
    args = parser.parse_args(argv)

    db = session_factory()
    try:
        try:
            lines = adjust(db, args.event_id, args.remove, dict(args.guests))
        except ValueError as e:
            db.rollback()
            print(f"Fehler: {e}", file=sys.stderr)
            return 1
        print("\n".join(lines))
        if not args.apply:
            db.rollback()
            print("\nNur Anzeige. Mit --apply wirklich ändern.")
            return 0
        db.commit()
        print("\nGespeichert.")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
