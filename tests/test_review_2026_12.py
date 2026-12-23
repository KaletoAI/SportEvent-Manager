"""Regressionen aus dem Code Review vom Dezember 2026."""

import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from conftest import admin_login, get_csrf, member_login
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import clock, mfa, scheduler, services
from app.database import SessionLocal
from app.main import app
from app.models.models import (
    Booking,
    Event,
    GuestBooking,
    Member,
    Payment,
    WaitlistEntry,
    utcnow,
)
from app.routes import member as member_routes


@pytest.fixture
def safe_client():
    """Unbehandelte Fehler kommen wie im Betrieb als 500 zurück."""
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def outbox(monkeypatch):
    mails = []

    async def fake_send_batch(subscription, batch):
        mails.extend(batch)
        return len(batch)

    monkeypatch.setattr(services, "send_batch", fake_send_batch)
    return mails


@pytest.fixture
def debt_setup(db, seed):
    """Sina ist Zahlungsempfängerin, Anna schuldet 5 €."""
    seed["sub"].payout_mode = "member"
    seed["super_member"].paypal_address = "sina@pay.me"
    seed["super_member"].credit = Decimal("50.00")
    seed["member"].credit = Decimal("-5.00")
    db.commit()
    return seed


def _request(db, event) -> GuestBooking:
    """Offene (unbestätigte) Gast-Anfrage."""
    gb = GuestBooking(event_id=event.id, name="Gustav", email="g@x.de", count=1)
    db.add(gb)
    db.flush()
    gb.confirmed_at = None
    db.commit()
    return gb


def _post(client, url, csrf, **data):
    return client.post(
        url, data={"csrf_token": csrf, **data}, follow_redirects=False
    )


# ── Nicht-ASCII-Eingaben ───────────────────────────────────────────────────


def test_admin_password_with_umlaut_is_just_wrong(safe_client):
    csrf = get_csrf(safe_client, "/admin/login")
    assert _post(safe_client, "/admin/login", csrf, password="pässwort").status_code == 401


def test_umlaut_code_does_not_reveal_registered_address(safe_client, seed):
    csrf = get_csrf(safe_client, "/member/login")
    _post(safe_client, "/member/login", csrf, email="anna@example.com")
    for email in ("anna@example.com", "unbekannt@example.com"):
        resp = _post(safe_client, "/member/login/code", csrf, email=email, code="ääääää")
        assert resp.status_code == 401


def test_umlaut_in_csrf_token_and_flash_signature(safe_client):
    get_csrf(safe_client, "/member/login")
    assert _post(safe_client, "/member/login", "ä", email="a@b.de").status_code == 400
    resp = safe_client.get("/member/login?msg=Phishing&sig=%C3%A4")
    assert resp.status_code == 200
    assert "Phishing" not in resp.text


def test_mfa_rejects_unicode_digits():
    assert mfa._matching_step("JBSWY3DPEHPK3PXP", "１２３４５６") is None


# ── Warteliste nach Terminbeginn ───────────────────────────────────────────


@pytest.mark.parametrize("hours, promoted", [(-1, 1), (1, 0)])
def test_waitlist_promotion_stops_at_event_start(
    client, db, seed, outbox, monkeypatch, hours, promoted
):
    event = seed["event"]
    event.max_participants = 2
    gb = GuestBooking(event_id=event.id, name="G", email="g@x.de", count=1)
    db.add_all(
        [
            gb,
            Booking(event_id=event.id, member_id=seed["super_member"].id),
            WaitlistEntry(event_id=event.id, member_id=seed["member"].id),
        ]
    )
    db.commit()
    now = datetime.combine(event.date, event.start_time) + timedelta(hours=hours)
    clock.set_override(db, event.date)
    monkeypatch.setattr(clock, "now", lambda session: now)

    csrf = member_login(client, "sina@example.com")
    _post(client, f"/member/guest-booking/{gb.id}/remove", csrf)
    assert db.query(GuestBooking).count() == 0
    assert db.query(Booking).filter_by(member_id=seed["member"].id).count() == promoted


def test_no_joining_the_waitlist_after_start(client, db, seed, monkeypatch):
    event = seed["event"]
    event.max_participants = 1
    db.add(Booking(event_id=event.id, member_id=seed["super_member"].id))
    db.commit()
    start = datetime.combine(event.date, event.start_time)
    monkeypatch.setattr(clock, "now", lambda session: start)
    resp = _post(client, f"/member/event/{event.id}/waitlist", member_login(client))
    assert "bereits%20begonnen" in resp.headers["location"]
    assert db.query(WaitlistEntry).count() == 0


# ── Zahlungsaufforderungen ─────────────────────────────────────────────────


def test_parallel_payment_requests_send_once(db, debt_setup, monkeypatch):
    sent = []

    async def slow_send(subscription, batch):
        await asyncio.sleep(0.05)
        sent.extend(batch)
        return len(batch)

    monkeypatch.setattr(services, "send_batch", slow_send)
    payee_id = debt_setup["super_member"].id

    async def tap_twice():
        with SessionLocal() as a, SessionLocal() as b:
            await asyncio.gather(
                *(
                    member_routes.send_payment_mails(None, "", s.get(Member, payee_id), s)
                    for s in (a, b)
                )
            )

    asyncio.run(tap_twice())
    assert len(sent) == 1


@pytest.mark.parametrize("fails", [False, True])
def test_failed_payment_request_keeps_old_timestamp(db, debt_setup, monkeypatch, fails):
    sub = debt_setup["sub"]
    before = sub.last_payment_request_at = utcnow() - timedelta(days=30)
    db.commit()

    async def broken_send(subscription, batch):
        if fails:
            raise RuntimeError("SMTP kaputt")
        return 0

    monkeypatch.setattr(services, "send_batch", broken_send)
    if fails:
        with pytest.raises(RuntimeError):
            asyncio.run(services.send_payment_requests(db, sub))
    else:
        assert asyncio.run(services.send_payment_requests(db, sub)) == (1, 0)
    db.expire_all()
    assert sub.last_payment_request_at == before


# ── Geldbeträge auf Cent ───────────────────────────────────────────────────


def _raw(db, sql):
    """Gespeicherte Werte ohne die Rundung des Numeric-Typs."""
    return sorted(row[0] for row in db.execute(text(sql)))


def test_transfer_is_rounded_to_cents(client, db, seed):
    csrf = admin_login(client)
    url = f"/admin/member/{seed['member'].id}/transfer"
    payee = seed["super_member"].id
    assert _post(client, url, csrf, payee_id=payee, amount="0.001").status_code == 422
    resp = _post(client, url, csrf, payee_id=payee, amount="10.125")
    assert "10%2C13" in resp.headers["location"]
    assert _raw(db, "SELECT amount FROM payments") == [-10.13, 10.13]


def test_credit_and_budget_are_rounded_to_cents(client, db, seed):
    csrf = admin_login(client)
    resp = _post(
        client, f"/admin/member/{seed['member'].id}/add-credit", csrf, amount="0.001"
    )
    assert "nicht%200" in resp.headers["location"]
    assert db.query(Payment).count() == 0
    _post(
        client, f"/admin/subscription/{seed['sub'].id}/extra-event", csrf,
        event_date=(date.today() + timedelta(days=9)).isoformat(),
        start_time="18:00", budget="10.129", max_participants="4", min_participants="1",
    )
    assert _raw(db, "SELECT abo_budget FROM events WHERE is_extra = 1") == [10.13]


# ── Anfragen ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("role", ["admin", "member"])
def test_guest_request_of_cancelled_event_cannot_be_confirmed(
    client, db, seed, outbox, role
):
    gb = _request(db, seed["event"])
    seed["event"].is_cancelled = True
    db.commit()
    csrf = admin_login(client) if role == "admin" else member_login(client, "sina@example.com")
    if role == "member":
        assert "Gustav" not in client.get("/member/dashboard").text
    resp = _post(client, f"/{role}/guest-booking/{gb.id}/confirm", csrf)
    assert "abgesagt" in resp.headers["location"]
    db.expire_all()
    assert gb.confirmed_at is None
    assert outbox == []


@pytest.mark.parametrize("role", ["admin", "member"])
def test_open_guest_request_cannot_be_marked_paid(client, db, seed, role):
    gb = _request(db, seed["event"])
    csrf = admin_login(client) if role == "admin" else member_login(client, "sina@example.com")
    resp = _post(client, f"/{role}/guest-booking/{gb.id}/paid", csrf, amount="5")
    assert "noch%20nicht%20best%C3%A4tigt" in resp.headers["location"]
    db.expire_all()
    assert gb.paid_at is None


def test_cancel_request_disappears_after_settlement(client, db, seed, outbox):
    event = seed["past_event"]
    db.add(
        Booking(
            event_id=event.id, member_id=seed["member"].id, cancel_requested_at=utcnow()
        )
    )
    db.commit()
    member_login(client, "sina@example.com")
    assert "offene Abmelde-Anfrage" in client.get("/member/dashboard").text
    asyncio.run(services.settle_and_notify(db, event))
    assert "offene Abmelde-Anfrage" not in client.get("/member/dashboard").text


# ── Sonstiges ──────────────────────────────────────────────────────────────


def test_failing_reminders_do_not_block_settlement(db, seed, monkeypatch):
    async def boom(session):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(scheduler, "send_cancel_reminders", boom)
    db.add(Booking(event_id=seed["past_event"].id, member_id=seed["member"].id))
    db.commit()
    asyncio.run(scheduler.run_jobs())
    db.expire_all()
    assert seed["past_event"].settled_at


def test_manual_mode_settlement_does_not_blame_smtp(client, db, seed):
    seed["sub"].payment_mail_mode = "manual"
    db.add(Booking(event_id=seed["past_event"].id, member_id=seed["member"].id))
    db.commit()
    resp = _post(
        client, f"/admin/event/{seed['past_event'].id}/settle", admin_login(client)
    )
    assert "SMTP" not in resp.headers["location"]
    assert "per%20Knopf" in resp.headers["location"]


@pytest.mark.parametrize("count, label", [(1, "+1 Gast"), (2, "+2 Gäste")])
def test_guest_plural(client, db, seed, count, label):
    for event in (seed["event"], seed["past_event"]):
        db.add(
            Booking(event_id=event.id, member_id=seed["member"].id, guest_count=count)
        )
    db.commit()
    member_login(client)
    page = client.get("/member/dashboard").text
    assert page.count(label) == 2
    assert "Gaste" not in page


@pytest.mark.parametrize("role", ["admin", "member"])
def test_extra_event_at_end_of_calendar(safe_client, db, seed, role):
    if role == "admin":
        csrf = admin_login(safe_client)
        url = f"/admin/subscription/{seed['sub'].id}/extra-event"
    else:
        csrf = member_login(safe_client, "sina@example.com")
        url = "/member/extra-event"
    resp = _post(
        safe_client, url, csrf, event_date="9999-12-31", start_time="23:00",
        budget="5", max_participants="4", min_participants="1",
    )
    assert "Ung%C3%BCltiges%20Datum" in resp.headers["location"]
    assert db.query(Event).filter(Event.is_extra.is_(True)).count() == 0


# ── Absage und Reaktivierung per Mail ──────────────────────────────────────


def _start(event) -> datetime:
    return datetime.combine(event.date, event.start_time)


def _fill(db, seed):
    """Anna angemeldet, ein bestätigter Gast, eine offene Anfrage (Gustav)."""
    event = seed["event"]
    db.add_all(
        [
            Booking(event_id=event.id, member_id=seed["member"].id),
            GuestBooking(event_id=event.id, name="Gerd", email="gerd@x.de", count=1),
            # gleiche Adresse wie das Mitglied → trotzdem nur eine Mail
            GuestBooking(event_id=event.id, name="A", email="anna@example.com", count=1),
            GuestBooking(event_id=event.id, name="Ohne Mail", email="", count=1),
        ]
    )
    _request(db, event)
    return event


@pytest.mark.parametrize("role", ["admin", "member"])
def test_cancelling_mails_everyone_booked(client, db, seed, outbox, role):
    event = _fill(db, seed)
    csrf = admin_login(client) if role == "admin" else member_login(client, "sina@example.com")
    resp = _post(client, f"/{role}/event/{event.id}/cancel", csrf, reduce_price="yes")
    assert sorted(m.to for m in outbox) == ["anna@example.com", "g@x.de", "gerd@x.de"]
    assert all(m.subject.startswith("Abgesagt: ") for m in outbox)
    assert "findet nicht statt" in outbox[0].body
    assert "3%20Personen%20per%20Mail%20informiert" in resp.headers["location"]
    _post(client, f"/{role}/event/{event.id}/cancel", csrf)
    assert len(outbox) == 3


def test_cancelling_after_start_sends_no_mail(client, db, seed, outbox, monkeypatch):
    event = _fill(db, seed)
    monkeypatch.setattr(clock, "now", lambda session: _start(event))
    _post(client, f"/admin/event/{event.id}/cancel", admin_login(client))
    db.expire_all()
    assert event.is_cancelled
    assert outbox == []


def test_cancelling_reports_unsent_mails(client, db, seed):
    """Ohne SMTP geht nichts raus – das muss der Organisator erfahren."""
    event = _fill(db, seed)
    resp = _post(client, f"/admin/event/{event.id}/cancel", admin_login(client))
    assert "nur%200%20von%203" in resp.headers["location"]


def test_reactivating_mails_confirmed_participants(client, db, seed, outbox):
    event = _fill(db, seed)
    event.is_cancelled = True
    db.commit()
    _post(client, f"/admin/event/{event.id}/reactivate", admin_login(client))
    assert sorted(m.to for m in outbox) == ["anna@example.com", "gerd@x.de"]
    assert "findet nun doch statt" in outbox[0].body


# ── Deaktivieren entfernt künftige Anmeldungen ─────────────────────────────


def test_deactivating_removes_future_bookings_only(client, db, seed, outbox):
    event, past, anna = seed["event"], seed["past_event"], seed["member"]
    event.max_participants = 1
    db.add_all(
        [
            Booking(event_id=event.id, member_id=anna.id, guest_count=0),
            Booking(event_id=past.id, member_id=anna.id),
            WaitlistEntry(event_id=event.id, member_id=seed["super_member"].id),
        ]
    )
    db.commit()
    csrf = admin_login(client)
    url = f"/admin/member/{anna.id}/edit"
    _post(client, url, csrf, name="Anna", email=anna.email, is_active="true")
    assert db.query(Booking).filter_by(member_id=anna.id).count() == 2
    resp = _post(client, url, csrf, name="Anna", email=anna.email)
    assert "1%20k%C3%BCnftige%20Anmeldung%20entfernt" in resp.headers["location"]
    db.expire_all()
    assert [b.event_id for b in db.query(Booking).filter_by(member_id=anna.id)] == [past.id]
    # der freie Platz geht an die Warteliste
    assert db.query(Booking).filter_by(event_id=event.id).one().member_id == seed["super_member"].id
    assert [m.to for m in outbox] == ["sina@example.com"]


def test_deactivating_keeps_booking_of_running_event(client, db, seed, monkeypatch):
    event, anna = seed["event"], seed["member"]
    db.add(Booking(event_id=event.id, member_id=anna.id))
    db.commit()
    monkeypatch.setattr(clock, "now", lambda session: _start(event))
    _post(
        client, f"/admin/member/{anna.id}/edit", admin_login(client),
        name="Anna", email=anna.email,
    )
    assert db.query(Booking).filter_by(member_id=anna.id).count() == 1


# ── Keine Anmeldung nach Terminbeginn ──────────────────────────────────────


@pytest.mark.parametrize("minutes, bookings", [(-1, 1), (0, 0)])
def test_member_booking_closes_at_start(client, db, seed, monkeypatch, minutes, bookings):
    event = seed["event"]
    now = _start(event) + timedelta(minutes=minutes)
    monkeypatch.setattr(clock, "now", lambda session: now)
    csrf = member_login(client)
    button = f'action="/member/event/{event.id}/book"'
    assert (button in client.get("/member/dashboard").text) == bool(bookings)
    _post(client, f"/member/event/{event.id}/book", csrf)
    assert db.query(Booking).count() == bookings


@pytest.mark.parametrize("minutes, bookings", [(-1, 1), (0, 0)])
def test_guest_booking_closes_at_start(client, db, seed, monkeypatch, minutes, bookings):
    event = seed["event"]
    now = _start(event) + timedelta(minutes=minutes)
    monkeypatch.setattr(clock, "now", lambda session: now)
    url = f"/g/{event.public_token}"
    csrf = get_csrf(client, "/member/login")
    assert ("Verbindlich buchen" in client.get(url).text) == bool(bookings)
    _post(client, f"{url}/book", csrf, name="Gerd", email="gerd@x.de", count="1")
    assert db.query(GuestBooking).count() == bookings


def test_abo_guest_link_moves_on_after_start(client, db, seed, monkeypatch):
    event = seed["event"]
    later = Event(
        subscription_id=event.subscription_id, date=event.date + timedelta(days=1),
        start_time=event.start_time, end_time=event.end_time,
        max_participants=4, min_participants=1,
    )
    db.add(later)
    db.commit()
    clock.set_override(db, event.date)
    url = f"/g/abo/{seed['sub'].guest_token}"
    for minutes, expected in ((-1, event), (0, later)):
        now = _start(event) + timedelta(minutes=minutes)
        monkeypatch.setattr(clock, "now", lambda session, now=now: now)
        assert f"/g/{expected.public_token}/book" in client.get(url).text


def test_admin_can_still_add_people_after_start(client, db, seed, outbox, monkeypatch):
    event = seed["event"]
    monkeypatch.setattr(clock, "now", lambda session: _start(event))
    csrf = admin_login(client)
    _post(client, f"/admin/event/{event.id}/book-member", csrf, member_id=seed["member"].id)
    _post(client, f"/admin/event/{event.id}/book-guest", csrf, name="Gerd", count="1")
    assert services.count_booked(db, event.id) == 2
