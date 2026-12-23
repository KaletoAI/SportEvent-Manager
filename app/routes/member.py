"""Member routes: passwordless login, dashboard, bookings, super functions."""

import secrets
from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from starlette.background import BackgroundTask

from app import clock, services
from app.auth import (
    SESSION_COOKIE,
    check_login_rate_limit,
    check_rate_limit,
    clear_session_cookie,
    create_session,
    destroy_session,
    get_current_member,
    get_session,
    require_member,
    require_super,
    set_session_cookie,
)
from app.config import settings
from app.database import get_db
from app.emailer import (
    Mail,
    cancel_request_email,
    login_link_email,
    send_batch,
    send_with_config,
    smtp_config_for,
)
from app.templates import TemplateResponse, format_date, format_euro
from app.web import (
    DEFAULT_MEMBER_PAGE,
    flash_redirect,
    parse_clock,
    public_base_url,
    safe_equal,
    safe_next,
)
from app.models.models import (
    Booking,
    Event,
    GuestBooking,
    LoginToken,
    Member,
    Payment,
    WaitlistEntry,
    utcnow,
)

router = APIRouter()

# Wrong code entries per login request before its code (and link) is burnt
MAX_CODE_ATTEMPTS = 5
# Login-link requests per email address within the login window
MAX_LINK_REQUESTS_PER_EMAIL = 5

NEUTRAL_LOGIN_MSG = (
    "Falls die Adresse registriert ist, ist ein Login-Link unterwegs – "
    "bitte Postfach prüfen."
)


def _redirect(msg: str, url: str = "/member/dashboard", mt: str = "success"):
    return flash_redirect(msg, url, mt)


# ── Login (Magic Link per E-Mail) ──────────────────────────────────────────


@router.get("/login")
async def login_page(
    request: Request,
    msg: str = "",
    mt: str = "success",
    next_url: str = Query("", alias="next", max_length=300),
    db: Session = Depends(get_db),
):
    next_url = safe_next(next_url)
    # Bereits eingeloggt (z. B. App-Neustart) → direkt ins Dashboard
    if get_current_member(request, db):
        return RedirectResponse(url=next_url, status_code=302)
    return TemplateResponse(
        "member/login.html",
        {"request": request, "msg": msg, "msg_type": mt, "next": next_url},
    )


@router.post("/login")
async def request_login_link(
    request: Request,
    email: str = Form(..., max_length=200),
    next_url: str = Form("", alias="next", max_length=300),
    db: Session = Depends(get_db),
):
    check_login_rate_limit(request, "member")
    email = services.normalize_email(email)
    next_url = safe_next(next_url)
    # Ziel nach dem Login (Mail-Link) wandert im Magic Link mit
    link_query = (
        "" if next_url == DEFAULT_MEMBER_PAGE else "?" + urlencode({"next": next_url})
    )
    # Also per address (any address, registered or not — stays neutral):
    # every request issues a fresh code, so this caps the guesses per mailbox
    check_rate_limit(
        f"member-email:{email}",
        MAX_LINK_REQUESTS_PER_EMAIL,
        settings.login_window_seconds,
        "Zu viele Login-Anforderungen für diese Adresse. Bitte später erneut versuchen.",
    )
    members = (
        db.query(Member)
        .filter(func.lower(Member.email) == email, Member.is_active == True)  # noqa: E712
        .all()
    )
    # Only the newest request counts: older links and codes expire
    if members:
        db.query(LoginToken).filter(
            LoginToken.member_id.in_([m.id for m in members])
        ).delete(synchronize_session=False)

    # One shared 6-digit code per request (works for all memberships)
    code = f"{secrets.randbelow(10**6):06d}"
    base = public_base_url(request)
    links = []
    for member in members:
        token = LoginToken(
            token=secrets.token_urlsafe(32),
            code=code,
            member_id=member.id,
            expires_at=utcnow() + timedelta(minutes=settings.login_token_minutes),
        )
        db.add(token)
        links.append(
            {
                "member": member,
                "url": f"{base}member/login/t/{token.token}{link_query}",
            }
        )
    db.commit()

    config = smtp_config_for(links[0]["member"].subscription) if links else None
    # Dev fallback: without SMTP show link and code directly (never in prod)
    show_links = links and config is None and settings.app_env != "production"
    response = TemplateResponse(
        "member/login.html",
        {
            "request": request,
            # Same answer for every address — no account enumeration
            "msg": NEUTRAL_LOGIN_MSG,
            "msg_type": "success",
            "code_email": email,
            "next": next_url,
            "dev_links": links if show_links else None,
            "dev_code": code if show_links else None,
        },
    )
    if links and config:
        # Sent after the response: equal response time for known and
        # unknown addresses (no timing oracle)
        member = links[0]["member"]
        mail = Mail(
            email,
            "Dein Anmelde-Link – SportAbo",
            login_link_email(
                member.name,
                [
                    (l["member"].subscription.name if len(links) > 1 else "", l["url"])
                    for l in links
                ],
                code,
            ),
        )
        response.background = BackgroundTask(send_with_config, config, [mail])
    return response


@router.post("/login/code")
async def login_with_code(
    request: Request,
    email: str = Form(..., max_length=200),
    code: str = Form(..., min_length=6, max_length=6),
    next_url: str = Form("", alias="next", max_length=300),
    db: Session = Depends(get_db),
):
    check_login_rate_limit(request, "member-code")
    email = services.normalize_email(email)
    now = utcnow()
    tokens = (
        db.query(LoginToken)
        .join(Member)
        .filter(
            func.lower(Member.email) == email,
            Member.is_active == True,  # noqa: E712
            LoginToken.expires_at >= now,
            LoginToken.code != "",
        )
        .all()
    )
    match = next(
        (t for t in tokens if safe_equal(t.code, code)), None
    )
    if not match:
        # Count the miss on every open token of this address; after
        # MAX_CODE_ATTEMPTS the code (and its link) is burnt
        for t in tokens:
            t.attempts += 1
            if t.attempts >= MAX_CODE_ATTEMPTS:
                db.delete(t)
        db.commit()
        return TemplateResponse(
            "member/login.html",
            {
                "request": request,
                "error": "Code ungültig oder abgelaufen – nach mehreren "
                "Fehlversuchen bitte einen neuen Link anfordern.",
                "code_email": email,
                "next": safe_next(next_url),
            },
            status_code=401,
        )
    member = match.member
    # All tokens of this request are used up
    for t in tokens:
        if t.code == match.code:
            db.delete(t)
    session = create_session(db, member_id=member.id)
    resp = RedirectResponse(url=safe_next(next_url), status_code=302)
    set_session_cookie(resp, session.token)
    return resp


def _valid_login_token(db: Session, token: str):
    """(row, error message) — expired rows are cleaned up on the way."""
    row = db.query(LoginToken).filter(LoginToken.token == token).first()
    if not row or row.expires_at < utcnow():
        if row:
            db.delete(row)
            db.commit()
        return None, "Login-Link ungültig oder abgelaufen – bitte neu anfordern."
    if not row.member or not row.member.is_active:
        return None, "Konto ist deaktiviert"
    return row, None


@router.get("/login/t/{token}")
async def login_link_page(
    request: Request,
    token: str,
    next_url: str = Query("", alias="next", max_length=300),
    db: Session = Depends(get_db),
):
    """Magic link target: only shows a confirm button. Mail scanners and
    link previews fetch links with GET — logging in here would burn the
    one-time token before the member even taps it."""
    row, error = _valid_login_token(db, token)
    if error:
        return _redirect(error, "/member/login", mt="error")
    return TemplateResponse(
        "member/login_confirm.html",
        {
            "request": request,
            "member": row.member,
            "token": token,
            "next": safe_next(next_url),
        },
    )


@router.post("/login/t/{token}")
async def login_with_token(
    request: Request,
    token: str,
    next_url: str = Form("", alias="next", max_length=300),
    db: Session = Depends(get_db),
):
    row, error = _valid_login_token(db, token)
    if error:
        return _redirect(error, "/member/login", mt="error")
    member = row.member
    db.delete(row)
    session = create_session(db, member_id=member.id)
    resp = RedirectResponse(url=safe_next(next_url), status_code=302)
    set_session_cookie(resp, session.token)
    return resp


@router.post("/logout")
async def logout(request: Request, db: Session = Depends(get_db)):
    """POST only (router CSRF check): a GET link or <img> must not be able
    to log anyone out."""
    destroy_session(db, request.cookies.get(SESSION_COOKIE))
    resp = RedirectResponse(url="/member/login", status_code=302)
    clear_session_cookie(resp)
    return resp


@router.get("/logout")
async def logout_get():
    """Old links/bookmarks: harmless, just back to the start page."""
    return RedirectResponse(url="/member/dashboard", status_code=302)


# ── Dashboard ──────────────────────────────────────────────────────────────


@router.get("/dashboard")
async def dashboard(
    request: Request,
    msg: str = "",
    mt: str = "success",
    tab: str = Query("", max_length=20),
    abo: str = Query("", max_length=64),
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    today = clock.today(db)
    upcoming_events = (
        db.query(Event)
        .filter(
            Event.subscription_id == member.subscription_id,
            Event.date >= today,
            Event.is_cancelled == False,  # noqa: E712
        )
        .order_by(Event.date)
        .all()
    )
    past_events = (
        db.query(Event)
        .filter(
            Event.subscription_id == member.subscription_id,
            Event.date < today,
            Event.is_cancelled == False,  # noqa: E712
        )
        .order_by(Event.date.desc())
        .limit(10)
        .all()
    )
    my_bookings = (
        db.query(Booking)
        .join(Event)
        .filter(Booking.member_id == member.id)
        .order_by(Event.date.desc())
        .all()
    )
    my_bookings_by_event = {b.event_id: b for b in my_bookings}
    booked_event_ids = set(my_bookings_by_event)
    all_events = upcoming_events + past_events
    booked_count = services.booked_counts(db, [e.id for e in all_events])
    free_by_event = {
        e.id: max(0, e.max_participants - booked_count[e.id])
        for e in upcoming_events
    }
    tiers_by_event = {
        e.id: services.price_tiers(e, limit=3) for e in upcoming_events
    }
    # Vorlauf-Modus: noch nicht freigeschaltete Termine → erster Buchungstag
    locked_until = {}
    guests_locked = set()  # eigener Vorlauf ja, Gäste erst ab Abo-Vorlauf
    for e in upcoming_events:
        start = services.member_bookable_from(member.subscription, e, member)
        if start and start > today:
            locked_until[e.id] = start
        abo_start = services.member_bookable_from(member.subscription, e)
        if abo_start and abo_start > today:
            guests_locked.add(e.id)
    # Warteliste: Länge pro Termin + eigene Position (1-basiert)
    waitlists = services.waitlist_members(db, [e.id for e in upcoming_events])
    waitlist_count = {eid: len(ids) for eid, ids in waitlists.items()}
    waitlist_pos = {
        eid: ids.index(member.id) + 1
        for eid, ids in waitlists.items()
        if member.id in ids
    }
    # Own charge per past event (from the ledger)
    my_charges = {
        p.event_id: p.amount
        for p in db.query(Payment)
        .filter(Payment.member_id == member.id, Payment.type == Payment.TYPE_CHARGE)
        .all()
    }
    payments = (
        db.query(Payment)
        .filter(Payment.member_id == member.id)
        .order_by(Payment.created_at.desc())
        .limit(20)
        .all()
    )
    spending = services.member_spending(db, member.id)
    payee = services.payee_info(db, member.subscription)
    is_payee = payee["member_id"] == member.id
    # Zahlungshinweis nur im Minus — bei manuellen Zahlungsmails erst nach
    # der Zahlungsaufforderung — und nie an sich selbst
    pay_amount = services.requested_debt(db, member)
    if pay_amount <= 0 or is_payee:
        payee = None
    pay_url = services.paypal_pay_url(payee["paypal_link"], pay_amount) if payee else ""
    # Zahlungsempfänger: Übersicht „Wer schuldet mir wie viel“
    debts = services.debtors(db, member.subscription) if is_payee else []
    guest_debts = services.guest_debts(db, member.subscription) if is_payee else []
    fellow_members = (
        db.query(Member)
        .filter(
            Member.subscription_id == member.subscription_id,
            Member.id != member.id,
        )
        .order_by(Member.name)
        .all()
    )
    # Weitere Mitgliedschaften derselben Person (gleiche E-Mail) → Umschalter
    other_memberships = (
        db.query(Member)
        .filter(
            Member.email == member.email,
            Member.id != member.id,
            Member.is_active == True,  # noqa: E712
        )
        .all()
    )

    # Mail-Link zu einem anderen eigenen Abo → Umschalten anbieten (POST)
    switch_offer = None
    if abo and abo != member.subscription_id:
        switch_offer = next(
            (m for m in other_memberships if m.subscription_id == abo), None
        )

    # Tab „Meine“: Anmeldungen aller aktiven Mitgliedschaften derselben Person,
    # damit man abo-übergreifend sieht, wann man wo spielt. Kommende Termine
    # nach Woche gruppiert (diese / nächste / später), vergangene separat.
    all_my_bookings = (
        db.query(Booking)
        .join(Event)
        .filter(Booking.member_id.in_([member.id] + [m.id for m in other_memberships]))
        .order_by(Event.date, Event.start_time)
        .all()
    )
    week_start = today - timedelta(days=today.weekday())
    booking_weeks = [
        {
            "key": key,
            "label": label,
            "start": week_start + timedelta(days=7 * i),
            "end": week_start + timedelta(days=7 * i + 6),
            "bookings": [],
        }
        for i, (key, label) in enumerate(
            [("current", "Diese Woche"), ("next", "Nächste Woche"), ("later", "Später")]
        )
    ]
    past_bookings = []
    for b in all_my_bookings:
        if b.event.date < today:
            past_bookings.append(b)
        else:
            weeks_ahead = min((b.event.date - week_start).days // 7, 2)
            booking_weeks[weeks_ahead]["bookings"].append(b)
    past_bookings.reverse()
    booking_weeks = [w for w in booking_weeks if w["bookings"]]

    # „Vergangene Termine“: die letzten Termine dieses Abos plus alle eigenen
    # früheren Anmeldungen (auch aus anderen Abos) in einer Liste, neueste
    # zuerst. Noch nicht abgerechnete Termine werden farbig gerahmt.
    my_member_ids = [member.id] + [m.id for m in other_memberships]
    past_by_event = {e.id: {"event": e, "booking": None} for e in past_events}
    for b in past_bookings:
        past_by_event.setdefault(b.event.id, {"event": b.event, "booking": None})
        past_by_event[b.event.id]["booking"] = b
    past_items = sorted(
        past_by_event.values(),
        key=lambda i: (i["event"].date, i["event"].start_time),
        reverse=True,
    )
    past_count = services.booked_counts(db, list(past_by_event))
    # Abgerechnet heißt nicht bezahlt: Supers sehen bei abgerechneten Terminen
    # ihres Abos, wie viele Gastzahlungen noch nicht abgehakt sind.
    past_open_payments = (
        services.open_guest_payments(
            db, [e.id for e in past_events if e.settled_at]
        )
        if member.is_super
        else {}
    )
    past_charges = {
        p.event_id: p.amount
        for p in db.query(Payment).filter(
            Payment.member_id.in_(my_member_ids),
            Payment.type == Payment.TYPE_CHARGE,
            Payment.event_id.in_(list(past_by_event)),
        )
    }

    # Teilnehmerzahl je kommendem Termin unter „Meine“ (auch fremde Abos)
    my_booked_count = services.booked_counts(
        db, [b.event.id for w in booking_weeks for b in w["bookings"]]
    )

    # Türcodes der kommenden Termine (Termine-Tab + „Meine“, alle Abos)
    door_codes = {e.id: services.door_code(e) for e in upcoming_events}
    for w in booking_weeks:
        door_codes.update(
            {b.event.id: services.door_code(b.event) for b in w["bookings"]}
        )

    # Kalender-Abo: persönlicher iCal-Feed (ein Link pro Person, alle Abos)
    cal_token = services.calendar_token(db, member)
    db.commit()
    calendar_url = f"{public_base_url(request)}kalender/{cal_token}.ics"
    calendar_webcal = "webcal://" + calendar_url.split("://", 1)[1]

    # Cancellation deadlines per upcoming event (hours before start)
    sub = member.subscription
    now = clock.now(db)
    cancel_state = {}
    for e in upcoming_events:
        start = datetime.combine(e.date, e.start_time)
        if e.settled_at:
            cancel_state[e.id] = "settled"
        elif now <= start - timedelta(hours=sub.cancel_hours_free):
            cancel_state[e.id] = "free"
        elif now <= start - timedelta(hours=sub.cancel_hours_approval):
            cancel_state[e.id] = "approval"
        else:
            cancel_state[e.id] = "closed"

    # Super members: pending cancellation requests + settleable events
    pending_requests = []
    settleable_events = []
    guest_requests = []
    if member.is_super:
        guest_requests = services.pending_guest_bookings(db, member.subscription_id)
        pending_requests = (
            db.query(Booking)
            .join(Event)
            .filter(
                Event.subscription_id == member.subscription_id,
                Booking.cancel_requested_at.isnot(None),
                Event.is_cancelled.is_(False),
                Event.settled_at.is_(None),
            )
            .order_by(Event.date)
            .all()
        )
        open_past = (
            db.query(Event)
            .filter(
                Event.subscription_id == member.subscription_id,
                Event.date < today,
                Event.is_cancelled == False,  # noqa: E712
                Event.settled_at.is_(None),
            )
            .order_by(Event.date)
            .all()
        )
        open_counts = services.booked_counts(db, [e.id for e in open_past])
        settleable_events = [
            {
                "event": e,
                "blocker": services.settle_blocker(db, e),
                "booked": open_counts[e.id],
            }
            for e in open_past
        ]

    return TemplateResponse(
        "member/dashboard.html",
        {
            "request": request,
            "member": member,
            "subscription": sub,
            "today": today,
            "date_override": clock.get_override(db),
            "upcoming_events": upcoming_events,
            "locked_until": locked_until,
            "started": {
                e.id for e in upcoming_events if services.has_started(db, e)
            },
            "guests_locked": guests_locked,
            "release_days": services.member_release_days(sub, member),
            "guest_days": services.guest_link_days(sub),
            "past_events": past_events,
            "my_bookings": my_bookings,
            "my_bookings_by_event": my_bookings_by_event,
            "booking_weeks": booking_weeks,
            "my_booked_count": my_booked_count,
            "switch_offer": switch_offer,
            "switch_next": (
                "/member/dashboard?" + urlencode({"tab": tab}) if tab.isalpha()
                else DEFAULT_MEMBER_PAGE
            ),
            "past_items": past_items,
            "past_count": past_count,
            "past_charges": past_charges,
            "past_open_payments": past_open_payments,
            "past_visible": 10,
            "multi_abo": bool(other_memberships),
            "calendar_url": calendar_url,
            "door_codes": door_codes,
            "calendar_webcal": calendar_webcal,
            "booked_event_ids": booked_event_ids,
            "free_by_event": free_by_event,
            "payments": payments,
            "spending": spending,
            "payee": payee,
            "pay_url": pay_url,
            "pay_amount": pay_amount,
            "is_payee": is_payee,
            "debts": debts,
            "debt_total": sum((d["debt"] for d in debts), Decimal("0.00")),
            "guest_debts": guest_debts,
            "payment_request_repeat": is_payee
            and services.payment_request_is_repeat(db, member.subscription),
            "fellow_members": fellow_members,
            "other_memberships": other_memberships,
            "booked_count": booked_count,
            "tiers_by_event": tiers_by_event,
            "waitlist_count": waitlist_count,
            "waitlist_pos": waitlist_pos,
            "my_charges": my_charges,
            "cancel_state": cancel_state,
            "pending_requests": pending_requests,
            "guest_requests": guest_requests,
            "settleable_events": settleable_events,
            "abo_guest_link": (
                f"{public_base_url(request)}g/abo/{sub.guest_token}"
                if member.is_super
                else ""
            ),
            "msg": msg,
            "msg_type": mt,
        },
    )


# ── Booking ────────────────────────────────────────────────────────────────


@router.post("/event/{event_id}/book")
async def book_event(
    request: Request,
    event_id: str,
    guest_count: int = Form(0, ge=0, le=20),
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    event = db.query(Event).filter(Event.id == event_id).first()
    if not event or event.subscription_id != member.subscription_id:
        return _redirect("Termin nicht gefunden", mt="error")
    if event.is_cancelled:
        return _redirect("Termin ist abgesagt", mt="error")
    if event.settled_at:
        return _redirect("Termin ist bereits abgerechnet", mt="error")
    if event.date < clock.today(db):
        return _redirect("Vergangene Termine können nicht gebucht werden", mt="error")
    if services.has_started(db, event):
        return _redirect(
            "Der Termin hat bereits begonnen – Anmelden nicht mehr möglich",
            mt="error",
        )
    if not services.is_released(db, event, member):
        start = services.member_bookable_from(event.subscription, event, member)
        return _redirect(
            f"Dieser Termin ist erst ab {format_date(start)} buchbar", mt="error"
        )
    if guest_count and not services.is_released(db, event):
        # Eigener (längerer) Vorlauf gilt nur für dich: Gäste nie vor den
        # anderen Mitgliedern, also erst ab dem Abo-Vorlauf.
        start = services.member_bookable_from(event.subscription, event)
        return _redirect(
            f"Gäste kannst du erst ab {format_date(start)} mitbringen", mt="error"
        )

    existing = (
        db.query(Booking)
        .filter(Booking.event_id == event_id, Booking.member_id == member.id)
        .first()
    )
    if existing:
        return _redirect("Du bist für diesen Termin bereits angemeldet", mt="error")

    booking = Booking(event_id=event_id, member_id=member.id, guest_count=guest_count)
    db.add(booking)
    db.flush()
    if services.count_booked(db, event_id) > event.max_participants:
        db.rollback()
        return _redirect("Termin ist ausgebucht", mt="error")
    # Booked directly → an old waitlist entry for this event is obsolete
    db.query(WaitlistEntry).filter(
        WaitlistEntry.event_id == event_id, WaitlistEntry.member_id == member.id
    ).delete(synchronize_session=False)
    db.commit()
    guests = f" (+{guest_count} Gäste)" if guest_count else ""
    return _redirect(f"Anmeldung bestätigt{guests}")


@router.post("/event/{event_id}/unbook")
async def unbook_event(
    request: Request,
    event_id: str,
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    booking = (
        db.query(Booking)
        .filter(Booking.event_id == event_id, Booking.member_id == member.id)
        .first()
    )
    if not booking:
        return _redirect("Keine Anmeldung gefunden", mt="error")
    event = booking.event
    if event.settled_at:
        return _redirect(
            "Termin ist bereits abgerechnet – Abmelden nicht mehr möglich",
            mt="error",
        )
    now = clock.now(db)
    start = datetime.combine(event.date, event.start_time)
    if now > start:
        return _redirect(
            "Der Termin hat bereits begonnen – Abmelden nicht mehr möglich",
            mt="error",
        )

    sub = member.subscription
    if now <= start - timedelta(hours=sub.cancel_hours_free):
        promoted = await services.remove_booking(db, booking)
        info = (
            f" – {promoted[0].name} rückt von der Warteliste nach"
            if promoted
            else ""
        )
        return _redirect(f"Abmeldung erfolgt{info}")

    if now <= start - timedelta(hours=sub.cancel_hours_approval):
        if booking.cancel_requested_at:
            return _redirect(
                "Abmelde-Anfrage läuft bereits – ein Super-Mitglied muss freigeben",
                mt="error",
            )
        booking.cancel_requested_at = utcnow()
        db.commit()
        # Notify all super members (best effort)
        supers = (
            db.query(Member)
            .filter(
                Member.subscription_id == sub.id,
                Member.is_super == True,  # noqa: E712
                Member.is_active == True,  # noqa: E712
            )
            .all()
        )
        await send_batch(
            sub,
            [
                Mail(
                    s.email,
                    f"Abmelde-Anfrage {format_date(event.date)} – {sub.name}",
                    cancel_request_email(
                        s.name, member.name, event.date.strftime("%d.%m.%Y"),
                        url=services.member_page_url(sub.id, "verwaltung"),
                    ),
                )
                for s in supers
            ],
        )
        return _redirect(
            "Abmeldefrist abgelaufen – Anfrage wurde an die Super-Mitglieder gesendet"
        )

    return _redirect(
        f"Abmelden nicht mehr möglich (Frist: {sub.cancel_hours_approval} Stunden vor Termin)",
        mt="error",
    )


@router.post("/calendar/renew")
async def renew_calendar_link(
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    """Replace the personal calendar feed link; the old one stops working."""
    services.calendar_token(db, member, renew=True)
    db.commit()
    return _redirect(
        "Neuer Kalender-Link erzeugt — trage ihn in deiner Kalender-App neu ein"
    )


@router.post("/switch/{target_id}")
async def switch_membership(
    request: Request,
    target_id: str,
    next_url: str = Form("", alias="next", max_length=300),
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    """Zwischen eigenen Mitgliedschaften (gleiche E-Mail) wechseln:
    die bestehende Geräte-Session zeigt danach auf das andere Abo."""
    target = db.query(Member).filter(Member.id == target_id).first()
    if (
        not target
        or target.email != member.email
        or not target.is_active
        or target.id == member.id
    ):
        return _redirect("Mitgliedschaft nicht gefunden", mt="error")
    session = get_session(db, request.cookies.get(SESSION_COOKIE))
    session.member_id = target.id
    db.commit()
    return _redirect(
        f"Gewechselt zu „{target.subscription.name}“", safe_next(next_url)
    )


@router.post("/transfer-received")
async def confirm_transfer_received(
    request: Request,
    payer_id: str = Form(...),
    amount: float = Form(..., ge=0.01, le=100000),
    note: str = Form("", max_length=200),
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    """Zahlungseingang bestätigen: der Zahler bekommt Guthaben gutgeschrieben,
    das eigene Guthaben sinkt (Vorstreck-Modell). Betrugssicher, weil der
    Bestätigende sich damit nur selbst belasten kann."""
    payer = db.query(Member).filter(Member.id == payer_id).first()
    if (
        not payer
        or payer.subscription_id != member.subscription_id
        or payer.id == member.id
    ):
        return _redirect("Ungültiger Zahler", mt="error")
    services.record_transfer(db, payer, member, services.to_money(amount), note)
    return _redirect(
        f"Zahlungseingang bestätigt: {payer.name} → du, {format_euro(services.to_money(amount))}"
    )


def _is_payee(db: Session, member: Member) -> bool:
    return services.payee_info(db, member.subscription)["member_id"] == member.id


@router.post("/payment-mails/mode")
async def set_payment_mail_mode(
    request: Request,
    mode: str = Form(...),
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    """Zahlungsempfänger: Abrechnungsmails automatisch oder per Knopf."""
    if not _is_payee(db, member):
        return _redirect("Nur der Zahlungsempfänger kann das einstellen", mt="error")
    if mode not in ("auto", "manual"):
        return _redirect("Ungültige Einstellung", mt="error")
    member.subscription.payment_mail_mode = mode
    db.commit()
    return _redirect(
        "Zahlungsmails gehen direkt nach jeder Abrechnung raus"
        if mode == "auto"
        else "Zahlungsmails verschickst du jetzt selbst per Knopf"
    )


@router.post("/payment-mails/send")
async def send_payment_mails(
    request: Request,
    last_sent: str = Form("", max_length=40),
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    """Zahlungsempfänger: gesammelte Zahlungsaufforderungen verschicken."""
    if not _is_payee(db, member):
        return _redirect(
            "Nur der Zahlungsempfänger kann Zahlungsaufforderungen senden",
            mt="error",
        )
    # Zweiter Klick auf eine veraltete Seite (Doppeltipp, zweiter Tab):
    # inzwischen wurde schon verschickt → nicht noch einmal senden.
    if last_sent != services.payment_request_token(member.subscription):
        return _redirect(services.PAYMENT_REQUEST_STALE, mt="error")
    count, sent = await services.send_payment_requests(db, member.subscription)
    msg, mt = services.payment_request_result(count, sent)
    return _redirect(msg, mt=mt)


@router.post("/paypal-link")
async def set_paypal_link(
    request: Request,
    paypal_link: str = Form("", max_length=200),
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    """Eigener PayPal-Link — gilt für alle Mitgliedschaften derselben Person."""
    link = services.normalize_paypal_link(paypal_link)
    if link is None:
        return _redirect(
            "Bitte einen PayPal-Link angeben, z. B. https://paypal.me/deinname",
            "/member/dashboard?tab=konto",
            mt="error",
        )
    for m in db.query(Member).filter(Member.email == member.email):
        m.paypal_link = link
    db.commit()
    return _redirect(
        "PayPal-Link gespeichert" if link else "PayPal-Link entfernt",
        "/member/dashboard?tab=konto",
    )


# ── Warteliste ─────────────────────────────────────────────────────────────


@router.post("/event/{event_id}/waitlist")
async def join_waitlist(
    request: Request,
    event_id: str,
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    event = db.query(Event).filter(Event.id == event_id).first()
    if not event or event.subscription_id != member.subscription_id:
        return _redirect("Termin nicht gefunden", mt="error")
    if event.is_cancelled or event.settled_at or event.date < clock.today(db):
        return _redirect("Für diesen Termin gibt es keine Warteliste", mt="error")
    if services.has_started(db, event):
        return _redirect(
            "Der Termin hat bereits begonnen – keine Warteliste mehr", mt="error"
        )
    if not services.is_released(db, event, member):
        start = services.member_bookable_from(event.subscription, event, member)
        return _redirect(
            f"Dieser Termin ist erst ab {format_date(start)} buchbar", mt="error"
        )
    if (
        db.query(Booking)
        .filter(Booking.event_id == event_id, Booking.member_id == member.id)
        .first()
    ):
        return _redirect("Du bist bereits angemeldet", mt="error")
    if services.free_spots(db, event) > 0:
        return _redirect("Es sind noch Plätze frei – melde dich direkt an", mt="error")
    if (
        db.query(WaitlistEntry)
        .filter(
            WaitlistEntry.event_id == event_id,
            WaitlistEntry.member_id == member.id,
        )
        .first()
    ):
        return _redirect("Du stehst bereits auf der Warteliste", mt="error")
    db.add(WaitlistEntry(event_id=event_id, member_id=member.id))
    db.commit()
    position = len(services.waitlist_entries(db, event_id))
    return _redirect(f"Auf der Warteliste – Platz {position}")


@router.post("/event/{event_id}/waitlist/leave")
async def leave_waitlist(
    request: Request,
    event_id: str,
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    deleted = (
        db.query(WaitlistEntry)
        .filter(
            WaitlistEntry.event_id == event_id,
            WaitlistEntry.member_id == member.id,
        )
        .delete()
    )
    db.commit()
    if not deleted:
        return _redirect("Du stehst nicht auf der Warteliste", mt="error")
    return _redirect("Von der Warteliste ausgetragen")


# ── Teilnehmerliste (alle Mitglieder des Abos) ─────────────────────────────


@router.get("/event/{event_id}/participants")
async def event_participants(
    request: Request,
    event_id: str,
    member: Member = Depends(require_member),
    db: Session = Depends(get_db),
):
    event = db.query(Event).filter(Event.id == event_id).first()
    if not event or event.subscription_id != member.subscription_id:
        return _redirect("Termin nicht gefunden", mt="error")
    bookings = db.query(Booking).filter(Booking.event_id == event_id).all()
    guest_bookings = (
        db.query(GuestBooking)
        .options(joinedload(GuestBooking.paid_member))
        .filter(GuestBooking.event_id == event_id)
        .all()
    )
    active_members = (
        db.query(Member)
        .filter(Member.subscription_id == event.subscription_id, Member.is_active)
        .order_by(Member.name)
        .all()
        if member.is_super
        else []
    )
    my_charge = (
        db.query(Payment)
        .filter(
            Payment.member_id == member.id,
            Payment.event_id == event_id,
            Payment.type == Payment.TYPE_CHARGE,
        )
        .first()
    )
    return TemplateResponse(
        "member/participants.html",
        {
            "request": request,
            "member": member,
            "event": event,
            "bookings": bookings,
            "guest_bookings": guest_bookings,
            "active_members": active_members,
            "total_booked": services.count_booked(db, event_id),
            "shares": services.event_shares(db, event),
            "tiers": services.price_tiers(event),
            "my_charge": my_charge,
            "waitlist": services.waitlist_entries(db, event_id),
            "is_past": event.date < clock.today(db),
            # Nach Beginn darf ein Super nur entfernen, solange die
            # Mindestzahl erreicht bleibt (services.removal_blocker)
            "is_started": services.has_started(db, event),
            "door_code": services.door_code(event),
            "payee": services.payee_info(db, event.subscription),
            "guest_link": (
                f"{public_base_url(request)}g/{event.public_token}"
                if member.is_super
                else None
            ),
        },
    )


# ── Super-Member: Termine verwalten ────────────────────────────────────────


def _own_event(db: Session, event_id: str, member: Member) -> Event | None:
    event = db.query(Event).filter(Event.id == event_id).first()
    if not event or event.subscription_id != member.subscription_id:
        return None
    return event


@router.post("/event/{event_id}/cancel")
async def super_cancel_event(
    request: Request,
    event_id: str,
    reduce_price: str = Form("no"),
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    event = _own_event(db, event_id, member)
    if not event:
        return _redirect("Termin nicht gefunden", mt="error")
    if event.settled_at:
        return _redirect("Abgerechnete Termine können nicht abgesagt werden", mt="error")
    if event.is_cancelled:
        return _redirect("Termin ist bereits abgesagt", mt="error")
    services.cancel_event(db, event, reduce_price=(reduce_price == "yes"))
    if event.is_extra:
        msg = "Zusatztermin abgesagt"
    elif reduce_price == "yes":
        msg = f"Termin abgesagt – Gesamtpreis um {format_euro(event.abo_budget)} reduziert"
    else:
        msg = "Termin abgesagt – Budget auf die restlichen Termine umgelegt"
    msg += await services.notify_event_status(db, event)
    return _redirect(msg)


@router.post("/event/{event_id}/settle")
async def super_settle_event(
    request: Request,
    event_id: str,
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    event = _own_event(db, event_id, member)
    if not event:
        return _redirect("Termin nicht gefunden", mt="error")
    blocker = services.settle_blocker(db, event)
    if blocker:
        return _redirect(blocker, mt="error")
    charged, total, sent = await services.settle_and_notify(db, event)
    mail_info = f", {sent} E-Mails" if sent else ""
    return _redirect(
        f"{charged} Buchungen abgerechnet, gesamt {format_euro(total)}{mail_info}"
    )


@router.post("/cancel-request/{booking_id}/approve")
async def approve_cancel_request(
    request: Request,
    booking_id: str,
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if (
        not booking
        or booking.event.subscription_id != member.subscription_id
        or not booking.cancel_requested_at
    ):
        return _redirect("Anfrage nicht gefunden", mt="error")
    if booking.event.settled_at:
        return _redirect("Termin ist bereits abgerechnet", mt="error")
    name = booking.member.name
    promoted = await services.remove_booking(db, booking)
    info = (
        f" – {promoted[0].name} rückt von der Warteliste nach" if promoted else ""
    )
    return _redirect(f"Abmeldung von {name} freigegeben{info}")


@router.post("/cancel-request/{booking_id}/reject")
async def reject_cancel_request(
    request: Request,
    booking_id: str,
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if (
        not booking
        or booking.event.subscription_id != member.subscription_id
        or not booking.cancel_requested_at
    ):
        return _redirect("Anfrage nicht gefunden", mt="error")
    booking.cancel_requested_at = None
    db.commit()
    return _redirect(f"Abmelde-Anfrage von {booking.member.name} abgelehnt")


@router.post("/extra-event")
async def super_create_extra_event(
    request: Request,
    event_date: str = Form(...),
    start_time: str = Form(""),
    start_hour: int | None = Form(None, ge=0, le=23),
    start_minute: int = Form(0, ge=0, le=59),
    duration_minutes: int = Form(120, ge=1, le=24 * 60),
    budget: float = Form(..., ge=0, le=100000),
    max_participants: int = Form(..., ge=1, le=500),
    min_participants: int = Form(..., ge=1, le=500),
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    back = "/member/dashboard"
    try:
        day = date.fromisoformat(event_date)
        start = parse_clock(start_time, start_hour, start_minute)
    except ValueError:
        return _redirect("Ungültiges Datum oder Uhrzeit", back, mt="error")
    if min_participants > max_participants:
        return _redirect("Mindestzahl darf das Maximum nicht übersteigen", back, mt="error")
    try:
        services.create_extra_event(
            db,
            member.subscription,
            day,
            start,
            duration_minutes,
            services.to_money(budget),
            max_participants,
            min_participants,
        )
    except IntegrityError:
        db.rollback()
        return _redirect("An diesem Tag existiert bereits ein Termin", back, mt="error")
    except OverflowError:  # Ende nach dem 31.12.9999
        db.rollback()
        return _redirect("Ungültiges Datum oder Uhrzeit", back, mt="error")
    return _redirect("Zusatztermin angelegt", back)


def _own_guest_request(db: Session, gb_id: str, member: Member):
    gb = db.query(GuestBooking).filter(GuestBooking.id == gb_id).first()
    if not gb or gb.event.subscription_id != member.subscription_id:
        return None
    return gb


def _guest_request_back(gb: GuestBooking, ret: str) -> str:
    if ret == "dashboard":
        return "/member/dashboard"
    return f"/member/event/{gb.event_id}/participants"


@router.post("/guest-booking/{gb_id}/confirm")
async def super_confirm_guest_booking(
    request: Request,
    gb_id: str,
    ret: str = Form(""),
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    gb = _own_guest_request(db, gb_id, member)
    if not gb:
        return _redirect("Gastbuchung nicht gefunden", mt="error")
    back = _guest_request_back(gb, ret)
    if gb.confirmed_at:
        return _redirect("Gastbuchung ist bereits bestätigt", back, mt="error")
    if gb.event.is_cancelled:
        return _redirect("Termin ist abgesagt", back, mt="error")
    await services.confirm_guest_booking(db, gb)
    return _redirect(f"Gastbuchung von {gb.name} bestätigt", back)


@router.post("/guest-booking/{gb_id}/reject")
async def super_reject_guest_booking(
    request: Request,
    gb_id: str,
    ret: str = Form(""),
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    gb = _own_guest_request(db, gb_id, member)
    if not gb:
        return _redirect("Gastbuchung nicht gefunden", mt="error")
    back = _guest_request_back(gb, ret)
    if gb.confirmed_at:
        return _redirect("Gastbuchung ist bereits bestätigt", back, mt="error")
    name = gb.name
    promoted = await services.reject_guest_booking(db, gb)
    info = f" – {promoted[0].name} rückt nach" if promoted else ""
    return _redirect(f"Gast-Anfrage von {name} abgelehnt{info}", back)


# Super-Mitglied korrigiert die Teilnehmerliste vor der Abrechnung, z. B.
# wenn jemand nicht erschienen ist, ohne sich abzumelden.


@router.post("/booking/{booking_id}/remove")
async def super_remove_booking(
    request: Request,
    booking_id: str,
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    booking = db.query(Booking).filter(Booking.id == booking_id).first()
    if not booking or booking.event.subscription_id != member.subscription_id:
        return _redirect("Anmeldung nicht gefunden", mt="error")
    event = booking.event
    back = f"/member/event/{event.id}/participants"
    if booking.member_id == member.id:
        return _redirect(
            "Dich selbst kannst du hier nicht entfernen – bitte normal abmelden",
            back,
            mt="error",
        )
    blocker = services.removal_blocker(db, event, 1 + booking.guest_count)
    if blocker:
        return _redirect(blocker, back, mt="error")
    removed = booking.member
    promoted = await services.remove_booking(db, booking)
    await services.notify_booking_removed(
        event, removed.email, removed.name, member.name,
        services.member_page_url(event.subscription_id, "meine"),
    )
    info = f" – {promoted[0].name} rückt nach" if promoted else ""
    return _redirect(f"Anmeldung von {removed.name} entfernt{info}", back)


@router.post("/guest-booking/{gb_id}/remove")
async def super_remove_guest_booking(
    request: Request,
    gb_id: str,
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    gb = db.query(GuestBooking).filter(GuestBooking.id == gb_id).first()
    if not gb or gb.event.subscription_id != member.subscription_id:
        return _redirect("Gastbuchung nicht gefunden", mt="error")
    event = gb.event
    back = f"/member/event/{event.id}/participants"
    if not gb.confirmed_at:
        return _redirect(
            "Offene Gast-Anfrage – bitte ablehnen statt entfernen", back, mt="error"
        )
    if gb.paid_at:
        return _redirect(
            "Gastbuchung ist als bezahlt markiert – erst die Bezahlt-Markierung zurücknehmen",
            back,
            mt="error",
        )
    blocker = services.removal_blocker(db, event, gb.count)
    if blocker:
        return _redirect(blocker, back, mt="error")
    name, email = gb.name, gb.email
    promoted = await services.remove_booking(db, gb)
    await services.notify_booking_removed(event, email, name, member.name)
    info = f" – {promoted[0].name} rückt nach" if promoted else ""
    return _redirect(f"Gastbuchung von {name} entfernt{info}", back)


@router.post("/guest-booking/{gb_id}/paid")
async def super_guest_paid(
    request: Request,
    gb_id: str,
    amount: float = Form(..., ge=0.01, le=100000),
    recipient_id: str = Form("", max_length=20),
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    gb = db.query(GuestBooking).filter(GuestBooking.id == gb_id).first()
    if not gb or gb.event.subscription_id != member.subscription_id:
        return _redirect("Gastbuchung nicht gefunden", mt="error")
    back = f"/member/event/{gb.event_id}/participants"
    if not gb.confirmed_at:
        return _redirect("Gast-Anfrage ist noch nicht bestätigt", back, mt="error")
    if gb.paid_at:
        return _redirect("Bereits als bezahlt markiert", back, mt="error")
    recipient, err = services.resolve_guest_payment_recipient(
        db, gb.event.subscription, recipient_id, actor_member=member
    )
    if err:
        return _redirect(err, back, mt="error")
    recipient = services.mark_guest_paid(
        db, gb, services.to_money(amount), recipient=recipient
    )
    info = f" – Gegenbuchung bei {recipient.name}" if recipient else ""
    return _redirect(
        f"Zahlung von {gb.name} erfasst: {format_euro(services.to_money(amount))}{info}", back
    )


@router.post("/guest-booking/{gb_id}/unpaid")
async def super_guest_unpaid(
    request: Request,
    gb_id: str,
    member: Member = Depends(require_super),
    db: Session = Depends(get_db),
):
    gb = db.query(GuestBooking).filter(GuestBooking.id == gb_id).first()
    if not gb or gb.event.subscription_id != member.subscription_id:
        return _redirect("Gastbuchung nicht gefunden", mt="error")
    back = f"/member/event/{gb.event_id}/participants"
    if not gb.paid_at:
        return _redirect("Nicht als bezahlt markiert", back, mt="error")
    services.unmark_guest_paid(db, gb)
    return _redirect(f"Bezahlt-Markierung von {gb.name} zurückgenommen", back)
