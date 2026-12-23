"""Shared domain logic: capacity, budgets, price tiers, settlement.

Pricing model (cost sharing with frozen budgets):
- Subscription.abo_price / default_price are TOTALS for the Abo period.
- Every regular event carries frozen budgets (abo_budget / normal_budget).
  `recompute_budgets` spreads the totals over the OPEN (not settled, not
  cancelled, not extra) events; settled events keep their budget.
- Extra events (is_extra) have their own budget outside the totals;
  members and guests pay the same share there.
- At an event, members split abo_budget, guests pay the normal_budget
  share — both divided by ALL participants of that event.
- Events take place only at min_participants or more; settlement below
  the minimum is refused (cancel the event instead).
"""

from calendar import monthrange
import re
import secrets
from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from app.emailer import (
    Mail,
    booking_removed_email,
    event_cancelled_email,
    event_reactivated_email,
    guest_confirmed_email,
    guest_payment_request_email,
    guest_rejected_email,
    guest_request_email,
    guest_settlement_email,
    minimum_participants_email,
    payment_request_email,
    send_batch,
    settlement_email,
    waitlist_promoted_email,
)
from app.web import app_url
from app.models.models import (
    Booking,
    Event,
    GuestBooking,
    Member,
    Payment,
    Person,
    Subscription,
    WaitlistEntry,
    utcnow,
)


# ── Input normalisation ────────────────────────────────────────────────────


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]+")


def clean_name(name: str) -> str:
    """One line of plain text: control characters (CR/LF, tabs, NUL …)
    become a space. Names end up in mail bodies — a line break there
    would let a guest append their own "instructions" to a real app mail."""
    return " ".join(_CONTROL_CHARS.sub(" ", name).split())


def normalize_email(email: str) -> str:
    """Emails are stored and compared lower-case without surrounding blanks,
    so "Kai@x.de " and "kai@x.de" are the same login."""
    return (email or "").strip().lower()


_PAYPAL_LINK = re.compile(
    r"^(?:https?://)?(?:www\.)?(paypal\.me|paypal\.com)(/[A-Za-z0-9._~%/?=&+-]+)$",
    re.IGNORECASE,
)


def normalize_paypal_link(value: str) -> Optional[str]:
    """PayPal-Link eines Mitglieds → 'https://paypal.me/…', '' (leer) oder
    None (ungültig). Nur PayPal-Domains: der Link landet als Button in
    Mails an andere — eine beliebige URL wäre ein Phishing-Kanal."""
    value = (value or "").strip()
    if not value:
        return ""
    match = _PAYPAL_LINK.match(value)
    if not match:
        return None
    host = "paypal.me" if match.group(1).lower() == "paypal.me" else "www.paypal.com"
    return f"https://{host}{match.group(2)}"


def paypal_pay_url(link: str, amount: Optional[Decimal] = None) -> str:
    """Zahl-Link für Mails: bei 'https://paypal.me/name' wird der Betrag
    angehängt ('…/name/12.50EUR'), PayPal füllt ihn dann vor."""
    if not link:
        return ""
    if amount and amount > 0 and re.fullmatch(r"https://paypal\.me/[^/?#]+/?", link):
        return f"{link.rstrip('/')}/{_cents(amount)}EUR"
    return link


# ── Capacity ───────────────────────────────────────────────────────────────


def has_started(db: Session, event: Event) -> bool:
    """From the start on nobody can book, wait or move up any more."""
    from app import clock

    return clock.now(db) >= datetime.combine(event.date, event.start_time)


def count_booked(db: Session, event_id: str) -> int:
    """Total occupied spots: members (1 + their guests) plus link guests."""
    member_spots = (
        db.query(func.coalesce(func.sum(Booking.guest_count + 1), 0))
        .filter(Booking.event_id == event_id)
        .scalar()
    )
    guest_spots = (
        db.query(func.coalesce(func.sum(GuestBooking.count), 0))
        .filter(GuestBooking.event_id == event_id)
        .scalar()
    )
    return int(member_spots) + int(guest_spots)


def count_confirmed(db: Session, event_id: str) -> int:
    """Participants who actually take part and pay: count_booked without
    open guest requests. Those reserve their spots (capacity, waitlist) but
    must not lower anybody's price before a super member confirmed them."""
    pending = (
        db.query(func.coalesce(func.sum(GuestBooking.count), 0))
        .filter(
            GuestBooking.event_id == event_id,
            GuestBooking.confirmed_at.is_(None),
        )
        .scalar()
    )
    return count_booked(db, event_id) - int(pending)


async def remove_booking(
    db: Session, booking: Booking | GuestBooking
) -> list[Member]:
    """Remove occupied spots, refill from the waitlist, then recruit if needed.

    Callers enforce their existing permission, settlement and payment guards.
    Pending guest reservations count here just as they do in count_booked.
    """
    event = booking.event
    previous_participants = count_booked(db, event.id)
    db.delete(booking)
    db.commit()
    promoted = await promote_from_waitlist(db, event)
    await _notify_minimum_participants(db, event, previous_participants)
    return promoted


def removal_blocker(db: Session, event: Event, spots: int) -> Optional[str]:
    """Why a super member may not remove `spots` participants (a member
    booking incl. its guests, or a link guest booking), or None.

    Before the start anything goes (the recruiting mail kicks in below the
    minimum). Afterwards the event must stay at the minimum, otherwise it
    could no longer be settled (settle_blocker)."""
    if event.settled_at:
        return "Termin ist bereits abgerechnet"
    if event.is_cancelled:
        return "Termin ist abgesagt"
    started = has_started(db, event)
    if started and count_booked(db, event.id) - spots < event.min_participants:
        return (
            f"Dann wäre der Termin unter der Mindestzahl ({event.min_participants}) "
            "und nicht mehr abrechenbar – bitte den Admin fragen"
        )
    return None


async def notify_booking_removed(
    event: Event, email: str, name: str, removed_by: str, url: str = ""
) -> None:
    """Tell the person a super member removed their booking (best effort)."""
    if not email:
        return
    from app.templates import format_date

    await send_batch(
        event.subscription,
        [
            Mail(
                email,
                f"Abgemeldet: {format_date(event.date)} – {event.subscription.name}",
                booking_removed_email(
                    clean_name(name), event.date.strftime("%d.%m.%Y"),
                    clean_name(removed_by), url,
                ),
            )
        ],
    )


async def _notify_minimum_participants(
    db: Session, event: Event, previous_participants: int
) -> None:
    """Send one search request per address only on a new minimum shortfall."""
    from app.templates import format_date

    if (
        previous_participants < event.min_participants
        or event.is_cancelled
        or event.settled_at
        or has_started(db, event)
    ):
        return
    participants = count_booked(db, event.id)
    if participants >= event.min_participants:
        return
    booked_member_ids = db.query(Booking.member_id).filter(
        Booking.event_id == event.id
    )
    members = (
        db.query(Member)
        .filter(
            Member.subscription_id == event.subscription_id,
            Member.is_active.is_(True),
            or_(Member.is_super.is_(True), Member.id.in_(booked_member_ids)),
        )
        .all()
    )
    guests = (
        db.query(GuestBooking)
        .filter(
            GuestBooking.event_id == event.id,
            GuestBooking.confirmed_at.isnot(None),
        )
        .all()
    )
    # Member names take precedence when a confirmed guest shares their address.
    recipients: dict[str, str] = {}
    for member in members:
        email = normalize_email(member.email)
        if email:
            recipients.setdefault(email, member.name)
    for guest in guests:
        email = normalize_email(guest.email)
        if email:
            recipients.setdefault(email, guest.name)
    await send_batch(
        event.subscription,
        [
            Mail(
                email,
                f"Mitspieler gesucht: {format_date(event.date)} – "
                f"{event.subscription.name}",
                minimum_participants_email(
                    name,
                    event.date.strftime("%d.%m.%Y"),
                    event.start_time.strftime("%H:%M"),
                    participants,
                    event.min_participants,
                    guest_url=guest_event_url(event),
                ),
            )
            for email, name in recipients.items()
        ],
    )


def free_spots(db: Session, event: Event) -> int:
    return max(0, event.max_participants - count_booked(db, event.id))


def booked_counts(db: Session, event_ids: list[str]) -> dict[str, int]:
    """count_booked for many events at once (two grouped queries instead
    of two per event)."""
    counts = dict.fromkeys(event_ids, 0)
    if not event_ids:
        return counts
    for event_id, spots in (
        db.query(Booking.event_id, func.sum(Booking.guest_count + 1))
        .filter(Booking.event_id.in_(event_ids))
        .group_by(Booking.event_id)
    ):
        counts[event_id] += int(spots or 0)
    for event_id, spots in (
        db.query(GuestBooking.event_id, func.sum(GuestBooking.count))
        .filter(GuestBooking.event_id.in_(event_ids))
        .group_by(GuestBooking.event_id)
    ):
        counts[event_id] += int(spots or 0)
    return counts


def open_guest_payments(db: Session, event_ids: list[str]) -> dict[str, int]:
    """Confirmed link-guest bookings not yet marked paid, per event (only
    events that have any). Settled ≠ paid: guests pay outside the ledger."""
    if not event_ids:
        return {}
    return dict(
        db.query(GuestBooking.event_id, func.count(GuestBooking.id))
        .filter(
            GuestBooking.event_id.in_(event_ids),
            GuestBooking.confirmed_at.is_not(None),
            GuestBooking.paid_at.is_(None),
        )
        .group_by(GuestBooking.event_id)
        .all()
    )


# ── Budgets ────────────────────────────────────────────────────────────────


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def to_money(value: float) -> Decimal:
    """Amount from a form field, rounded to cents. SQLite stores whatever
    it gets, so an unrounded 0.001 would end up in ledger and balance."""
    return _cents(Decimal(str(value)))


def recompute_budgets(db: Session, subscription: Subscription) -> None:
    """Spread the Abo totals over the open regular events.

    Settled events keep their frozen budget; whatever remains of the
    totals is divided evenly among the open events. Extra events are
    never touched. Caller commits.
    """
    regular = [
        e
        for e in subscription.events
        if not e.is_extra and not e.is_cancelled
    ]
    settled = [e for e in regular if e.settled_at]
    open_events = [e for e in regular if not e.settled_at]
    if not open_events:
        return
    abo_rest = subscription.abo_price - sum(
        (e.abo_budget for e in settled), Decimal("0.00")
    )
    normal_rest = subscription.default_price - sum(
        (e.normal_budget for e in settled), Decimal("0.00")
    )
    n = len(open_events)
    for e in open_events:
        e.abo_budget = _cents(max(abo_rest, Decimal("0")) / n)
        e.normal_budget = _cents(max(normal_rest, Decimal("0")) / n)


def cancel_event(db: Session, event: Event, reduce_price: bool) -> None:
    """Cancel a regular event, answering the price question:

    reduce_price=True  → the Abo totals shrink by this event's budgets
                         (remaining budgets stay unchanged).
    reduce_price=False → totals stay, the budget is redistributed over
                         the remaining open events (they get pricier).

    Extra events just get cancelled (their budget is outside the totals).
    """
    event.is_cancelled = True
    if not event.is_extra:
        if reduce_price:
            sub = event.subscription
            sub.abo_price = max(Decimal("0.00"), sub.abo_price - event.abo_budget)
            sub.default_price = max(
                Decimal("0.00"), sub.default_price - event.normal_budget
            )
        recompute_budgets(db, event.subscription)
    db.commit()


def reactivate_event(db: Session, event: Event) -> None:
    """Undo a cancellation. Note: a price reduction chosen at cancel time
    is NOT restored automatically — adjust the Abo prices if needed."""
    event.is_cancelled = False
    if not event.is_extra:
        recompute_budgets(db, event.subscription)
    db.commit()


async def notify_event_status(db: Session, event: Event) -> str:
    """Tell everyone booked that the event was cancelled or, after a
    reactivation, takes place after all. One mail per address, nothing once
    the event has started. Returns the addition for the flash message.

    Open guest requests only hear about the cancellation: after a
    reactivation they still wait for a super member's decision."""
    from app.templates import format_date

    if has_started(db, event):
        return ""
    guests = db.query(GuestBooking).filter(GuestBooking.event_id == event.id)
    if not event.is_cancelled:
        guests = guests.filter(GuestBooking.confirmed_at.is_not(None))
    # Member names and links win when a guest shares their address
    recipients: dict[str, tuple[str, str]] = {}
    for booking in event.bookings:
        recipients.setdefault(
            normalize_email(booking.member.email),
            (booking.member.name, member_page_url(event.subscription_id, "termine")),
        )
    for gb in guests:
        recipients.setdefault(
            normalize_email(gb.email), (gb.name, guest_event_url(event))
        )
    recipients.pop("", None)
    if not recipients:
        return ""
    label, build = (
        ("Abgesagt", event_cancelled_email)
        if event.is_cancelled
        else ("Findet doch statt", event_reactivated_email)
    )
    sent = await send_batch(
        event.subscription,
        [
            Mail(
                email,
                f"{label}: {format_date(event.date)} – {event.subscription.name}",
                build(
                    clean_name(name),
                    event.date.strftime("%d.%m.%Y"),
                    event.start_time.strftime("%H:%M"),
                    url=url,
                ),
            )
            for email, (name, url) in recipients.items()
        ],
    )
    if sent < len(recipients):
        return (
            f" – Achtung: nur {sent} von {len(recipients)} Personen "
            "per Mail erreicht"
        )
    persons = "Person" if sent == 1 else "Personen"
    return f" – {sent} {persons} per Mail informiert"


async def remove_future_bookings(db: Session, member: Member) -> int:
    """Free the spots of a deactivated member in every event that hasn't
    started yet (cancelled ones too, they may be reactivated). Events
    already played stay booked and get settled. Returns how many."""
    bookings = [
        b
        for b in member.bookings
        if not b.event.settled_at and not has_started(db, b.event)
    ]
    for booking in bookings:
        await remove_booking(db, booking)
    return len(bookings)


def create_extra_event(
    db: Session,
    subscription: Subscription,
    event_date: date,
    start_time: time,
    duration_minutes: int,
    budget: Decimal,
    max_participants: int,
    min_participants: int,
) -> Event:
    """Extra event outside the Abo totals: everyone pays the same share
    of its own budget. Raises IntegrityError if the date is taken."""
    from datetime import datetime

    end_dt = datetime.combine(event_date, start_time) + timedelta(
        minutes=duration_minutes
    )
    event = Event(
        subscription_id=subscription.id,
        date=event_date,
        start_time=start_time,
        end_time=end_dt.time(),
        max_participants=max_participants,
        min_participants=min_participants,
        abo_budget=budget,
        normal_budget=budget,
        is_extra=True,
    )
    db.add(event)
    db.commit()
    db.refresh(event)
    return event


# ── Abo guest link ─────────────────────────────────────────────────────────


def next_guest_event(db: Session, subscription: Subscription) -> Optional[Event]:
    """The event the Abo-wide guest link points to: the next one that has
    not started and is neither cancelled nor settled (extra events included)."""
    from app import clock

    now = clock.now(db)
    return (
        db.query(Event)
        .filter(
            Event.subscription_id == subscription.id,
            Event.is_cancelled.is_(False),
            Event.settled_at.is_(None),
            or_(
                Event.date > now.date(),
                and_(Event.date == now.date(), Event.start_time > now.time()),
            ),
        )
        .order_by(Event.date, Event.start_time)
        .first()
    )


def guest_bookable_from(subscription: Subscription, event: Event) -> date:
    """First day guests can book `event` via the Abo-wide link (without
    the rolling release; see guest_release_date)."""
    return event.date - timedelta(days=subscription.guest_days_ahead)


# ── Rolling booking release ────────────────────────────────────────────────


def member_release_days(
    subscription: Subscription, member: Optional[Member] = None
) -> int:
    """Booking lead time in days: the member's own value, else the Abo's."""
    if member is not None and member.release_days_ahead is not None:
        return member.release_days_ahead
    return subscription.release_days_ahead


def member_bookable_from(
    subscription: Subscription, event: Event, member: Optional[Member] = None
) -> Optional[date]:
    """First day `member` may book `event`; None = no restriction (mode
    "all", or an extra event — those are always open)."""
    if subscription.release_mode != "rolling" or event.is_extra:
        return None
    return event.date - timedelta(days=member_release_days(subscription, member))


def is_released(db: Session, event: Event, member: Optional[Member] = None) -> bool:
    """Whether `member` may book `event` today (clock.today)."""
    from app import clock

    start = member_bookable_from(event.subscription, event, member)
    return start is None or start <= clock.today(db)


def guest_release_date(subscription: Subscription, event: Event) -> date:
    """First day guests can book `event` via the Abo-wide link: never
    before the members (the Abo's lead time, not a member override)."""
    member_start = member_bookable_from(subscription, event)
    guest_start = guest_bookable_from(subscription, event)
    return max(guest_start, member_start) if member_start else guest_start


def guest_link_days(subscription: Subscription) -> int:
    """Days before a regular event the Abo-wide guest link opens it (for
    display; matches guest_release_date)."""
    if subscription.release_mode == "rolling":
        return min(subscription.guest_days_ahead, subscription.release_days_ahead)
    return subscription.guest_days_ahead


def guest_locked_until(db: Session, event: Event) -> Optional[date]:
    """For the per-event guest link: None when bookable now, else the
    first day it will be. Only the rolling release applies here (in mode
    "all" the event link stays bookable at once, as before)."""
    from app import clock

    start = member_bookable_from(event.subscription, event)
    if start is None or start <= clock.today(db):
        return None
    return start


# ── Guest requests (confirmation by super members) ────────────────────────


def guest_needs_approval(db: Session, event: Event) -> bool:
    """Call after adding a link booking (flushed): anything beyond
    min_participants needs a super member's confirmation — a booking
    that straddles the minimum as a whole."""
    return count_booked(db, event.id) > event.min_participants


def pending_guest_bookings(db: Session, subscription_id: str) -> list[GuestBooking]:
    """Open guest requests of an Abo (cancelled events excluded), next
    event first."""
    return (
        db.query(GuestBooking)
        .join(Event)
        .filter(
            Event.subscription_id == subscription_id,
            Event.is_cancelled.is_(False),
            GuestBooking.confirmed_at.is_(None),
        )
        .order_by(Event.date, GuestBooking.created_at)
        .all()
    )


async def notify_guest_request(db: Session, gb: GuestBooking) -> None:
    """Mail every active super member of the Abo about a new request."""
    from app.templates import format_date

    event = gb.event
    sub = event.subscription
    supers = (
        db.query(Member)
        .filter(
            Member.subscription_id == sub.id,
            Member.is_super.is_(True),
            Member.is_active.is_(True),
        )
        .all()
    )
    await send_batch(
        sub,
        [
            Mail(
                s.email,
                f"Gast-Anfrage {format_date(event.date)} – {sub.name}",
                guest_request_email(
                    # defensiv auch für ältere Buchungen vor clean_name
                    s.name, clean_name(gb.name), gb.count,
                    event.date.strftime("%d.%m.%Y"),
                    url=member_page_url(sub.id, "verwaltung"),
                ),
            )
            for s in supers
        ],
    )


def guest_max_share(event: Event) -> Decimal:
    """What a guest pays at most: the share at min_participants."""
    return price_tiers(event, limit=1)[0]["guest"]


def door_code(event: Event) -> str:
    """Effective door code: the event's own, else the Abo's season code."""
    return event.door_code or event.subscription.door_code or ""


# ── Direktlinks für Mails ("" ohne BASE_URL → kein Button) ──────────────────


def member_page_url(subscription_id: str, tab: str) -> str:
    """Dashboard-Tab eines Abos; `abo` bietet den Wechsel an, falls die
    Session gerade auf einem anderen Abo derselben Person steht."""
    return app_url(f"member/dashboard?tab={tab}&abo={subscription_id}")


def find_guest_booking(db: Session, event_id: str, email: str) -> Optional[GuestBooking]:
    """The guest booking of this (normalised) address for the event, if any —
    one booking per address and event, whoever created it."""
    if not email:
        return None
    return (
        db.query(GuestBooking)
        .filter(GuestBooking.event_id == event_id, GuestBooking.email == email)
        .order_by(GuestBooking.id)
        .first()
    )


def guest_booking_url(gb: GuestBooking) -> str:
    return app_url(f"g/{gb.event.public_token}/buchung/{gb.token}")


def guest_event_url(event: Event) -> str:
    return app_url(f"g/{event.public_token}")


async def confirm_guest_booking(db: Session, gb: GuestBooking) -> None:
    """Confirm a request and tell the guest (with max price + payee)."""
    gb.confirmed_at = utcnow()
    db.commit()
    await send_guest_confirmation(db, gb)


async def send_guest_confirmation(db: Session, gb: GuestBooking) -> None:
    """Mail a confirmed guest booking: max price, payee and door code."""
    from app.templates import format_date, format_euro

    event = gb.event
    if not gb.email:
        return
    payee = payee_info(db, event.subscription)
    await send_batch(
        event.subscription,
        [
            Mail(
                gb.email,
                f"Gastbuchung bestätigt: {format_date(event.date)} – "
                f"{event.subscription.name}",
                guest_confirmed_email(
                    gb.name,
                    event.date.strftime("%d.%m.%Y"),
                    event.start_time.strftime("%H:%M"),
                    gb.count,
                    format_euro(guest_max_share(event) * gb.count),
                    payee["paypal"],
                    payee["name"],
                    door_code(event),
                    url=guest_booking_url(gb),
                    pay_url=payee["paypal_link"],
                ),
            )
        ],
    )


async def reject_guest_booking(db: Session, gb: GuestBooking) -> list[Member]:
    """Remove a request through the shared waitlist/recruitment flow and tell
    the rejected guest. Returns the members promoted from the waitlist."""
    from app.templates import format_date

    event = gb.event
    name, email = gb.name, gb.email
    promoted = await remove_booking(db, gb)
    if email:
        await send_batch(
            event.subscription,
            [
                Mail(
                    email,
                    f"Gastanfrage {format_date(event.date)} – "
                    f"{event.subscription.name}",
                    guest_rejected_email(name, event.date.strftime("%d.%m.%Y")),
                )
            ],
        )
    return promoted


# ── Waitlist ───────────────────────────────────────────────────────────────


def waitlist_entries(db: Session, event_id: str) -> list[WaitlistEntry]:
    return (
        db.query(WaitlistEntry)
        .filter(WaitlistEntry.event_id == event_id)
        .order_by(WaitlistEntry.created_at)
        .all()
    )


def waitlist_members(db: Session, event_ids: list[str]) -> dict[str, list[str]]:
    """Member ids on the waitlist per event, FIFO order (one query)."""
    result: dict[str, list[str]] = {event_id: [] for event_id in event_ids}
    if not event_ids:
        return result
    for event_id, member_id in (
        db.query(WaitlistEntry.event_id, WaitlistEntry.member_id)
        .filter(WaitlistEntry.event_id.in_(event_ids))
        .order_by(WaitlistEntry.created_at)
    ):
        result[event_id].append(member_id)
    return result


async def promote_from_waitlist(db: Session, event: Event) -> list[Member]:
    """Fill freed spots from the waitlist (FIFO): the first entries become
    bookings (without guests) and get notified by mail. Call after
    anything that frees spots. Returns the promoted members."""
    from app import clock

    if event.is_cancelled or event.settled_at or event.date < clock.today(db):
        return []
    # Once it has started nobody can react any more — a no-show removed
    # then must not book (and charge) someone who isn't there
    if has_started(db, event):
        return []
    promoted = []
    while free_spots(db, event) > 0:
        entry = (
            db.query(WaitlistEntry)
            .filter(WaitlistEntry.event_id == event.id)
            .order_by(WaitlistEntry.created_at)
            .first()
        )
        if not entry:
            break
        member = entry.member
        db.delete(entry)
        # Stale entries (member deleted/deactivated or meanwhile booked
        # directly) are dropped instead of blocking the queue
        already_booked = member is not None and (
            db.query(Booking)
            .filter(Booking.event_id == event.id, Booking.member_id == member.id)
            .first()
            is not None
        )
        if member is None or not member.is_active or already_booked:
            db.commit()
            continue
        db.add(Booking(event_id=event.id, member_id=member.id, guest_count=0))
        db.commit()
        promoted.append(member)
    date_str = event.date.strftime("%d.%m.%Y")
    await send_batch(
        event.subscription,
        [
            Mail(
                m.email,
                f"Nachgerückt: {date_str} – {event.subscription.name}",
                waitlist_promoted_email(
                    m.name, date_str, event.start_time.strftime("%H:%M"),
                    url=member_page_url(event.subscription_id, "termine"),
                ),
            )
            for m in promoted
        ],
    )
    return promoted


# ── Prices & tiers ─────────────────────────────────────────────────────────


def per_person_share(total: Decimal, participants: int) -> Decimal:
    """Cost share per person when `participants` people split `total`."""
    if participants <= 0:
        return Decimal("0.00")
    return _cents(total / participants)


def event_shares(db: Session, event: Event) -> dict:
    """Per-person prices based on the event's current participants —
    estimates until settlement, afterwards the frozen settled values."""
    if event.settled_at and event.settled_participants is not None:
        return {
            "participants": event.settled_participants,
            "member_share": event.settled_member_share,
            "guest_share": event.settled_guest_share,
        }
    # Offene Gast-Anfragen zahlen (noch) nicht mit — sonst sinkt der Preis
    # für alle, bevor die Anfrage bestätigt ist.
    participants = count_confirmed(db, event.id)
    return {
        "participants": participants,
        "member_share": per_person_share(event.abo_budget, participants),
        "guest_share": per_person_share(event.normal_budget, participants),
    }


def price_tiers(event: Event, limit: Optional[int] = None) -> list[dict]:
    """Price ladder from min_participants up to max_participants:
    [{'n': 4, 'member': …, 'guest': …}, {'n': 5, …}, …]"""
    start = max(1, event.min_participants)
    end = max(start, event.max_participants)
    tiers = [
        {
            "n": n,
            "member": per_person_share(event.abo_budget, n),
            "guest": per_person_share(event.normal_budget, n),
        }
        for n in range(start, end + 1)
    ]
    return tiers[:limit] if limit else tiers


# ── Settlement ─────────────────────────────────────────────────────────────


def charge_note(event: Event, guest_count: int) -> str:
    """Ledger note of a settlement charge, e.g. 'Teilnahme 09.12.2026 (+1 Gäste)'."""
    note = f"Teilnahme {event.date.strftime('%d.%m.%Y')}"
    if event.is_extra:
        note = f"Zusatztermin {event.date.strftime('%d.%m.%Y')}"
    if guest_count:
        note += f" (+{guest_count} Gäste)"
    return note


def settle_event(db: Session, event: Event) -> tuple[int, Decimal, dict]:
    """Charge every member booking of the event against their credit.

    Members pay their share of abo_budget, their guests the normal_budget
    share. Link guests are not charged here (no account) — the admin
    collects their share via PayPal (shown in the UI).

    Idempotent via `event.settled_at`. Returns (charged, total, shares).
    Caller must ensure the event is settleable (not cancelled, not
    settled, min_participants reached).
    """
    shares = event_shares(db, event)
    total = Decimal("0.00")
    charged = 0
    for booking in event.bookings:
        amount = shares["member_share"] + booking.guest_count * shares["guest_share"]
        note = charge_note(event, booking.guest_count)
        payment = Payment(
            member_id=booking.member_id,
            amount=-amount,
            type=Payment.TYPE_CHARGE,
            event_id=event.id,
            note=note,
        )
        booking.member.credit -= amount
        db.add(payment)
        total += amount
        charged += 1
    event.settled_at = utcnow()
    event.settled_participants = shares["participants"]
    event.settled_member_share = shares["member_share"]
    event.settled_guest_share = shares["guest_share"]
    db.commit()
    return charged, total, shares


async def settle_and_notify(db: Session, event: Event) -> tuple[int, Decimal, int]:
    """Settle the event, then email each charged member (best effort;
    skipped without SMTP config). Returns (charged, total, emails sent)."""
    from app.templates import format_date, format_euro

    charged, total, shares = settle_event(db, event)
    payee = payee_info(db, event.subscription)
    subject = f"Abrechnung {format_date(event.date)} – {event.subscription.name}"
    mails = []
    # Manueller Modus: keine Abrechnungsmail an Mitglieder und Link-Gäste —
    # der Zahlungsempfänger verschickt gesammelte Aufforderungen per Knopf.
    if event.subscription.payment_mail_mode == "manual":
        return charged, total, 0
    for booking in event.bookings:
        member = booking.member
        amount = shares["member_share"] + booking.guest_count * shares["guest_share"]
        mails.append(
            Mail(
                member.email,
                subject,
                settlement_email(
                    member.name,
                    event.date.strftime("%d.%m.%Y"),
                    format_euro(amount),
                    format_euro(member.credit),
                    payee["paypal"],
                    payee["name"],
                    is_payee=(payee["member_id"] == member.id),
                    open_items=open_item_lines(open_items(db, member)),
                    debt=format_euro(-member.credit),
                    url=member_page_url(event.subscription_id, "konto"),
                    pay_url=paypal_pay_url(payee["paypal_link"], -member.credit),
                ),
            )
        )
    # Link-Gäste: kein Ledger, aber Abrechnungsmail mit Zahlungsziel —
    # bereits als bezahlt markierte Gäste bekommen keine Zahlungsaufforderung.
    guest_bookings = (
        db.query(GuestBooking).filter(GuestBooking.event_id == event.id).all()
    )
    for gb in guest_bookings:
        if not gb.email or gb.paid_at:
            continue
        amount = gb.count * shares["guest_share"]
        mails.append(
            Mail(
                gb.email,
                subject,
                guest_settlement_email(
                    gb.name,
                    event.date.strftime("%d.%m.%Y"),
                    gb.count,
                    format_euro(amount),
                    payee["paypal"],
                    payee["name"],
                    pay_url=paypal_pay_url(payee["paypal_link"], amount),
                ),
            )
        )
    sent = await send_batch(event.subscription, mails)
    return charged, total, sent


def settle_blocker(db: Session, event: Event) -> Optional[str]:
    """Why this event cannot be settled right now, or None if it can."""
    from app import clock

    if event.is_cancelled:
        return "Abgesagte Termine werden nicht abgerechnet"
    if event.settled_at:
        return "Termin ist bereits abgerechnet"
    if event.date > clock.today(db):
        return "Termin liegt in der Zukunft"
    pending = (
        db.query(func.count(GuestBooking.id))
        .filter(
            GuestBooking.event_id == event.id,
            GuestBooking.confirmed_at.is_(None),
        )
        .scalar()
    )
    if pending:
        return (
            f"Noch {pending} offene Gast-Anfrage{'n' if pending > 1 else ''} "
            "– bitte bestätigen oder ablehnen"
        )
    participants = count_booked(db, event.id)
    if participants < event.min_participants:
        return (
            f"Mindestteilnehmerzahl nicht erreicht "
            f"({participants} von {event.min_participants}) – bitte Termin absagen"
        )
    return None


def delete_subscription(db: Session, subscription: Subscription) -> None:
    """Delete an Abo with EVERYTHING attached to it: events, bookings,
    guest bookings, members, their ledgers, sessions and login tokens.
    Irreversible — the caller must confirm with the user. Entries in the
    central person directory are kept."""
    from app.models.models import LoginToken, UserSession

    # Preserve the retention clock before removing the memberships.
    season_ends = _person_season_ends(db)
    emails = {normalize_email(m.email) for m in subscription.members}
    persons = db.query(Person).filter(
        func.lower(func.trim(Person.email)).in_(emails)
    ).all()
    for person in persons:
        person.last_season_end = season_ends[normalize_email(person.email)]

    event_ids = [e.id for e in subscription.events]
    member_ids = [m.id for m in subscription.members]
    if event_ids or member_ids:
        db.query(WaitlistEntry).filter(
            WaitlistEntry.event_id.in_(event_ids)
            | WaitlistEntry.member_id.in_(member_ids)
        ).delete(synchronize_session=False)
    if event_ids:
        db.query(GuestBooking).filter(
            GuestBooking.event_id.in_(event_ids)
        ).delete(synchronize_session=False)
        db.query(Booking).filter(Booking.event_id.in_(event_ids)).delete(
            synchronize_session=False
        )
    if member_ids:
        db.query(Payment).filter(Payment.member_id.in_(member_ids)).delete(
            synchronize_session=False
        )
        db.query(LoginToken).filter(
            LoginToken.member_id.in_(member_ids)
        ).delete(synchronize_session=False)
        db.query(UserSession).filter(
            UserSession.member_id.in_(member_ids)
        ).delete(synchronize_session=False)
    db.query(Event).filter(Event.subscription_id == subscription.id).delete(
        synchronize_session=False
    )
    db.query(Member).filter(Member.subscription_id == subscription.id).delete(
        synchronize_session=False
    )
    # The rows are gone already — keep the ORM cascade from deleting them again
    db.expire(subscription, ["events", "members"])
    db.delete(subscription)
    db.commit()


# ── Central user directory ─────────────────────────────────────────────────


def _person_season_ends(db: Session) -> dict[str, date]:
    """Latest season end per normalised email, including inactive members."""
    email = func.lower(func.trim(Member.email))
    return dict(
        db.query(email, func.max(Subscription.end_date))
        .join(Subscription, Member.subscription_id == Subscription.id)
        .group_by(email)
        .all()
    )


def purge_stale_persons(db: Session) -> int:
    """Delete orphaned directory entries once the retention period expires."""
    from app import clock
    from app.config import settings

    today = clock.today(db)
    season_ends = _person_season_ends(db)
    deleted = 0
    for person in db.query(Person).all():
        season_end = season_ends.get(normalize_email(person.email))
        if season_end is not None:
            person.last_season_end = season_end
        elif person.last_season_end is None:
            # Altbestand: ohne bekanntes Saisonende beginnt die Frist jetzt.
            person.last_season_end = today
        else:
            year, month = divmod(
                person.last_season_end.year * 12
                + person.last_season_end.month - 1
                + settings.data_retention_months,
                12,
            )
            month += 1
            day = min(person.last_season_end.day, monthrange(year, month)[1])
            deadline = date(year, month, day)
            if today >= deadline:
                db.delete(person)
                deleted += 1
    db.commit()
    return deleted


def upsert_person(
    db: Session, name: str, email: str, paypal_address: str = ""
) -> Person:
    """Keep the central directory in sync (one entry per email).
    Caller commits."""
    email = normalize_email(email)
    person = db.query(Person).filter(Person.email == email).first()
    if person:
        person.name = name
        if paypal_address:
            person.paypal_address = paypal_address
    else:
        person = Person(
            email=email, name=name, paypal_address=paypal_address or ""
        )
        db.add(person)
    return person


def calendar_token(db: Session, member: Member, renew: bool = False) -> str:
    """Secret of the member's personal iCal feed (one per person/email,
    shared by all memberships). Created on first use; `renew` replaces it
    so the old feed URL stops working. Caller commits."""
    person = db.query(Person).filter(Person.email == member.email).first()
    if person is None:
        person = upsert_person(db, member.name, member.email, member.paypal_address)
    if renew or not person.calendar_token:
        person.calendar_token = secrets.token_urlsafe(24)
    return person.calendar_token


# ── Payout target ──────────────────────────────────────────────────────────


def payee_info(db: Session, subscription: Subscription) -> dict:
    """Where payments should go.

    payout_mode == "member": the active member with the highest credit
    and a PayPal address (the one who fronted the money). Paying them
    is recorded as a transfer (payer +, payee −). Falls back to the
    central address when no member qualifies.
    """
    if subscription.payout_mode == "member":
        member = (
            db.query(Member)
            .filter(
                Member.subscription_id == subscription.id,
                Member.is_active == True,  # noqa: E712
                Member.paypal_address != "",
                Member.paypal_address.isnot(None),
            )
            .order_by(Member.credit.desc())
            .first()
        )
        if member:
            return {
                "paypal": member.paypal_address,
                "paypal_link": member.paypal_link or "",
                "name": member.name,
                "member_id": member.id,
            }
    return {
        "paypal": subscription.paypal_address or "",
        "paypal_link": "",
        "name": None,
        "member_id": None,
    }


def record_transfer(
    db: Session, payer: Member, payee: Member, amount: Decimal, note: str = ""
) -> None:
    """Record a real-money payment between members (Vorstreck-Modell):
    the payer's balance rises, the payee's falls — the payee got their
    fronted money back. Caller validates amount > 0 and same subscription."""
    suffix = f" ({note})" if note else ""
    db.add(
        Payment(
            member_id=payer.id,
            amount=amount,
            type=Payment.TYPE_DEPOSIT,
            note=f"Zahlung an {payee.name}{suffix}",
        )
    )
    db.add(
        Payment(
            member_id=payee.id,
            amount=-amount,
            type=Payment.TYPE_DEPOSIT,
            note=f"Erhalten von {payer.name}{suffix}",
        )
    )
    payer.credit += amount
    payee.credit -= amount
    db.commit()


_DEFAULT_RECIPIENT = object()


def resolve_guest_payment_recipient(
    db: Session,
    subscription: Subscription,
    recipient_id: str,
    actor_member: Optional[Member] = None,
) -> tuple[Optional[Member], Optional[str]]:
    """Validiert den gewählten Empfänger einer Gastzahlung ('central', '' oder
    member_id). Gibt (recipient, fehlertext) zurück; recipient=None bedeutet
    zentrale Kasse ohne Gegenbuchung."""
    payee = payee_info(db, subscription)
    allow_central = subscription.payout_mode == "central" or not payee["member_id"]
    if recipient_id == "central":
        if allow_central:
            return None, None
        return None, "Ungültiger Zahlungsempfänger"
    if not recipient_id:
        if (
            actor_member is not None
            and payee["member_id"]
            and payee["member_id"] != actor_member.id
        ):
            return None, "Bitte Zahlungsempfänger auswählen"
        if payee["member_id"]:
            return db.get(Member, payee["member_id"]), None
        return None, None
    recipient = db.get(Member, recipient_id)
    if (
        not recipient
        or recipient.subscription_id != subscription.id
        or not recipient.is_active
    ):
        return None, "Ungültiger Zahlungsempfänger"
    return recipient, None


def mark_guest_paid(
    db: Session,
    gb: GuestBooking,
    amount: Decimal,
    recipient: Optional[Member] | object = _DEFAULT_RECIPIENT,
) -> Optional[Member]:
    """Gastzahlung als erhalten markieren. Hat ein Mitglied das Geld
    erhalten (recipient), sinkt dessen Guthaben um den Betrag (Gegenbuchung) —
    bei zentraler Kasse (recipient=None) wird nur der Status gespeichert.
    Ohne Angabe von recipient gilt payee_info. Caller validates amount > 0
    and not yet paid. Returns the credited member, if any."""
    if recipient is _DEFAULT_RECIPIENT:
        payee = payee_info(db, gb.event.subscription)
        recipient = (
            db.get(Member, payee["member_id"]) if payee["member_id"] else None
        )
    if recipient is not None:
        db.add(
            Payment(
                member_id=recipient.id,
                amount=-amount,
                type=Payment.TYPE_DEPOSIT,
                event_id=gb.event_id,
                note=f"Gastzahlung von {gb.name} erhalten",
            )
        )
        recipient.credit -= amount
    gb.paid_at = utcnow()
    gb.paid_amount = amount
    gb.paid_member_id = recipient.id if recipient is not None else None
    db.commit()
    return recipient


def unmark_guest_paid(db: Session, gb: GuestBooking) -> None:
    """Bezahlt-Markierung zurücknehmen. Die Gegenbuchung wird gelöscht statt
    storniert — ein Fehlklick hinterlässt so keine Spur im Kontoauszug des
    Empfängers. Nur wenn sie nicht mehr zu finden ist, gibt es eine
    Storno-Buchung."""
    if gb.paid_member_id and gb.paid_amount:
        recipient = db.get(Member, gb.paid_member_id)
        if recipient:
            original = (
                db.query(Payment)
                .filter(
                    Payment.member_id == recipient.id,
                    Payment.event_id == gb.event_id,
                    Payment.amount == -gb.paid_amount,
                    Payment.note == f"Gastzahlung von {gb.name} erhalten",
                )
                .order_by(Payment.created_at.desc(), Payment.id.desc())
                .first()
            )
            if original:
                db.delete(original)
            else:
                db.add(
                    Payment(
                        member_id=recipient.id,
                        amount=gb.paid_amount,
                        type=Payment.TYPE_DEPOSIT,
                        event_id=gb.event_id,
                        note=f"Storno Gastzahlung von {gb.name}",
                    )
                )
            recipient.credit += gb.paid_amount
    gb.paid_at = None
    gb.paid_amount = None
    gb.paid_member_id = None
    db.commit()


# ── Offene Beträge & Zahlungsaufforderungen ────────────────────────────────


def open_items(db: Session, member: Member) -> list[dict]:
    """Welche Belastungen das Minus eines Mitglieds ausmachen.

    Das Konto kennt keine Einzelrechnungen: Zahlungen gleichen hier die
    ältesten Belastungen zuerst aus. Offen sind also die jüngsten
    Belastungen, die zusammen das Minus ergeben — die älteste davon ggf.
    nur teilweise ('partial'). Ältester Posten zuerst; leer ohne Minus.
    """
    rest = -member.credit
    if rest <= 0:
        return []
    debits = (
        db.query(Payment)
        .filter(Payment.member_id == member.id, Payment.amount < 0)
        .order_by(Payment.created_at.desc(), Payment.id.desc())
        .all()
    )
    items = []
    for p in debits:
        if rest <= 0:
            break
        amount = min(-p.amount, rest)
        items.append(
            {
                "note": p.note or "Belastung",
                "amount": amount,
                "partial": amount < -p.amount,
            }
        )
        rest -= amount
    if rest > 0:
        # Minus ohne passende Buchung (Altdaten, direkt gesetztes Guthaben)
        items.append({"note": "Übertrag", "amount": rest, "partial": False})
    items.reverse()
    return items


def requested_debt(db: Session, member: Member) -> Decimal:
    """Betrag für den Minus-Hinweis im Dashboard (0 = kein Hinweis).

    Automatische Zahlungsmails: das ganze Minus. Manuell per Knopf: nur was
    mit der letzten Zahlungsaufforderung angefordert wurde — Belastungen
    danach kommen erst mit der nächsten Aufforderung dazu, Zahlungen danach
    zählen sofort. Ohne bisherigen Versand gibt es noch nichts zu zahlen."""
    zero = Decimal("0.00")
    subscription = member.subscription
    if subscription.payment_mail_mode != "manual":
        return max(-member.credit, zero)
    last = subscription.last_payment_request_at
    if not last:
        return zero
    later_charges = (
        db.query(func.coalesce(func.sum(Payment.amount), 0))
        .filter(
            Payment.member_id == member.id,
            Payment.type == Payment.TYPE_CHARGE,
            Payment.created_at > last,
        )
        .scalar()
    )
    return max(-(member.credit - Decimal(later_charges)), zero)


def open_item_lines(items: list[dict]) -> list[tuple[str, str]]:
    """Offene Posten für Mails: (Bezeichnung, Betrag)."""
    from app.templates import format_euro

    return [
        (
            item["note"] + (" (Rest)" if item["partial"] else ""),
            format_euro(item["amount"]),
        )
        for item in items
    ]


def debtors(db: Session, subscription: Subscription) -> list[dict]:
    """Wer schuldet wie viel: alle Mitglieder des Abos im Minus außer dem
    aktuellen Zahlungsempfänger, höchster Betrag zuerst.
    [{'member', 'debt', 'items'}]"""
    payee_id = payee_info(db, subscription)["member_id"]
    members = (
        db.query(Member)
        .filter(Member.subscription_id == subscription.id, Member.credit < 0)
        .all()
    )
    result = [
        {"member": m, "debt": -m.credit, "items": open_items(db, m)}
        for m in members
        if m.id != payee_id
    ]
    result.sort(key=lambda d: (-d["debt"], d["member"].name))
    return result


def guest_debts(db: Session, subscription: Subscription) -> list[dict]:
    """Offene Gastzahlungen: bestätigte Link-Gäste abgerechneter Termine,
    die noch nicht als bezahlt markiert sind — je Gast (E-Mail, sonst
    Name) zusammengefasst, höchster Betrag zuerst.
    [{'name', 'email', 'debt', 'items': [{'note', 'amount', 'event'}]}]"""
    rows = (
        db.query(GuestBooking)
        .join(Event, GuestBooking.event_id == Event.id)
        .filter(
            Event.subscription_id == subscription.id,
            Event.settled_at.is_not(None),
            Event.is_cancelled == False,  # noqa: E712
            GuestBooking.confirmed_at.is_not(None),
            GuestBooking.paid_at.is_(None),
        )
        .order_by(Event.date, GuestBooking.created_at)
        .all()
    )
    by_guest: dict[str, dict] = {}
    for gb in rows:
        amount = gb.count * event_shares(db, gb.event)["guest_share"]
        if amount <= 0:
            continue
        email = normalize_email(gb.email)
        entry = by_guest.setdefault(
            email or f"name:{gb.name}",
            {"name": gb.name, "email": email, "debt": Decimal("0.00"), "items": []},
        )
        persons = f" ({gb.count} Personen)" if gb.count > 1 else ""
        entry["items"].append(
            {
                "note": f"Gast {gb.event.date.strftime('%d.%m.%Y')}{persons}",
                "amount": amount,
                "event": gb.event,
            }
        )
        entry["debt"] += amount
    result = list(by_guest.values())
    result.sort(key=lambda g: (-g["debt"], g["name"]))
    return result


def payment_request_is_repeat(db: Session, subscription: Subscription) -> bool:
    """Wurden Zahlungsaufforderungen schon verschickt und seitdem kein
    Termin des Abos abgerechnet? Dann wäre ein erneuter Versand dieselbe
    Mail noch einmal — die Oberfläche fragt deshalb ausdrücklich nach."""
    last = subscription.last_payment_request_at
    if not last:
        return False
    newer = (
        db.query(func.count(Event.id))
        .filter(Event.subscription_id == subscription.id, Event.settled_at > last)
        .scalar()
    )
    return not newer


def payment_request_token(subscription: Subscription) -> str:
    """Stand des letzten Versands — das Formular schickt ihn mit, so
    erkennt der Server einen zweiten Klick auf eine veraltete Seite."""
    last = subscription.last_payment_request_at
    return last.isoformat() if last else ""


async def send_payment_requests(
    db: Session, subscription: Subscription
) -> tuple[int, int]:
    """Gesammelte Zahlungsaufforderung an jedes Mitglied im Minus und an
    jeden Link-Gast mit offener Zahlung: offener Betrag, offene Posten,
    Zahlungsziel. Returns (Empfänger, mails sent)."""
    from app.templates import format_euro

    payee = payee_info(db, subscription)
    open_debts = debtors(db, subscription)
    open_guests = guest_debts(db, subscription)
    subject = f"Zahlungsaufforderung – {subscription.name}"
    mails = [
        Mail(
            d["member"].email,
            subject,
            payment_request_email(
                d["member"].name,
                subscription.name,
                format_euro(d["debt"]),
                open_item_lines(d["items"]),
                payee["paypal"],
                payee["name"],
                url=member_page_url(subscription.id, "konto"),
                pay_url=paypal_pay_url(payee["paypal_link"], d["debt"]),
            ),
        )
        for d in open_debts
        if d["member"].email
    ]
    mails += [
        Mail(
            g["email"],
            subject,
            guest_payment_request_email(
                g["name"],
                subscription.name,
                format_euro(g["debt"]),
                [(i["note"], format_euro(i["amount"])) for i in g["items"]],
                payee["paypal"],
                payee["name"],
                pay_url=paypal_pay_url(payee["paypal_link"], g["debt"]),
            ),
        )
        for g in open_guests
        if g["email"]
    ]
    recipients = len(open_debts) + len(open_guests)
    if not mails:
        return recipients, 0
    # Claim the send BEFORE awaiting SMTP: a second request arriving
    # meanwhile then carries a stale last_sent and is refused. Undone when
    # nothing went out.
    previous = subscription.last_payment_request_at
    subscription.last_payment_request_at = utcnow()
    db.commit()
    sent = 0
    try:
        sent = await send_batch(subscription, mails)
    finally:
        if not sent:
            subscription.last_payment_request_at = previous
            db.commit()
    return recipients, sent


PAYMENT_REQUEST_STALE = (
    "Die Zahlungsaufforderungen wurden gerade eben schon verschickt – "
    "nichts erneut gesendet. Zum nochmaligen Versand bitte erneut bestätigen."
)


def payment_request_result(count: int, sent: int) -> tuple[str, str]:
    """Flash message (text, type) after send_payment_requests."""
    if not count:
        return "Niemand ist im Minus – keine Zahlungsaufforderung nötig", "success"
    if not sent:
        return "Kein E-Mail-Versand konfiguriert – keine Mails verschickt", "error"
    return (
        f"{sent} Zahlungsaufforderung{'en' if sent != 1 else ''} verschickt",
        "success",
    )


# ── Stats ──────────────────────────────────────────────────────────────────


def member_spending(db: Session, member_id: str) -> dict:
    """Ledger aggregates for one member."""
    return spending_by_member(db, [member_id])[member_id]


def spending_by_member(db: Session, member_ids: list[str]) -> dict[str, dict]:
    """Ledger aggregates (deposited / spent) for many members, one query."""
    result = {
        m: {"deposited": Decimal("0.00"), "spent": Decimal("0.00")}
        for m in member_ids
    }
    if not member_ids:
        return result
    rows = (
        db.query(
            Payment.member_id,
            Payment.type,
            func.coalesce(func.sum(Payment.amount), 0),
        )
        .filter(Payment.member_id.in_(member_ids))
        .group_by(Payment.member_id, Payment.type)
    )
    for member_id, ptype, total in rows:
        value = Decimal(str(total)).quantize(Decimal("0.01"))
        if ptype == Payment.TYPE_DEPOSIT:
            result[member_id]["deposited"] = value
        elif ptype == Payment.TYPE_CHARGE:
            result[member_id]["spent"] = -value
    return result
