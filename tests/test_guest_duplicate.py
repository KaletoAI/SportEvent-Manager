"""Eine Gastbuchung pro E-Mail-Adresse und Termin: Wer schon angemeldet ist
(per Link oder vom Admin), wird nicht doppelt gebucht, und der Admin-Gast
mit E-Mail erfährt von seiner Anmeldung."""

import pytest

from app import services
from app.models.models import Booking, GuestBooking
from tests.conftest import admin_login, get_csrf


@pytest.fixture
def outbox(monkeypatch):
    mails = []

    async def fake_send_batch(subscription, batch):
        mails.extend({"to": m.to, "subject": m.subject, "body": m.body} for m in batch)
        return len(batch)

    monkeypatch.setattr(services, "send_batch", fake_send_batch)
    return mails


@pytest.fixture
def ev(db, seed):
    event = seed["event"]
    event.min_participants = 2
    event.max_participants = 6
    db.commit()
    return event


def _link_book(client, event, email="gast@example.com", name="Gast", count=1):
    csrf = get_csrf(client, f"/g/{event.public_token}")
    return client.post(
        f"/g/{event.public_token}/book",
        data={"name": name, "email": email, "count": count, "csrf_token": csrf},
        follow_redirects=False,
    )


def _admin_book(client, event, email, name="Gast", count=1):
    csrf = admin_login(client)
    return client.post(
        f"/admin/event/{event.id}/book-guest",
        data={"name": name, "email": email, "count": count, "csrf_token": csrf},
        follow_redirects=False,
    )


def test_admin_guest_with_email_gets_confirmation(client, db, ev, outbox):
    resp = _admin_book(client, ev, "Gast@Example.com")
    assert "Best%C3%A4tigung%20per%20Mail" in resp.headers["location"]
    assert [m["to"] for m in outbox] == ["gast@example.com"]
    assert "bestätigt" in outbox[0]["subject"]


def test_admin_guest_without_email_gets_no_mail(client, db, ev, outbox):
    resp = _admin_book(client, ev, "")
    assert "angemeldet" in resp.headers["location"]
    assert "per%20Mail" not in resp.headers["location"]
    assert outbox == []
    # Ohne Adresse keine Dublettenprüfung: ein zweiter namenloser Gast geht
    _admin_book(client, ev, "", name="Zweiter")
    assert db.query(GuestBooking).count() == 2


def test_link_booking_of_admin_guest_is_not_duplicated(client, db, seed, ev, outbox):
    """Der gemeldete Fall: Admin legt den Gast an, der Gast bucht per Link —
    über der Mindestzahl ging das als zweite Buchung + Anfrage an die Supers."""
    db.add(Booking(event_id=ev.id, member_id=seed["member"].id, guest_count=1))
    db.commit()
    _admin_book(client, ev, "gast@example.com", count=2)
    outbox.clear()

    resp = _link_book(client, ev, " GAST@example.com ")
    loc = resp.headers["location"]
    assert loc.startswith(f"/g/{ev.public_token}?")
    assert "bereits" in loc and "mt=error" in loc
    assert "/buchung/" not in loc  # keine Buchungsseite (Türcode) für Fremde
    db.expire_all()
    assert db.query(GuestBooking).count() == 1
    assert services.count_booked(db, ev.id) == 4
    # Nur der Gast bekommt (erneut) seine Bestätigung, kein Super eine Anfrage
    assert [m["to"] for m in outbox] == ["gast@example.com"]
    assert "bestätigt" in outbox[0]["subject"]


def test_second_link_booking_of_pending_request(client, db, seed, ev, outbox):
    db.add(Booking(event_id=ev.id, member_id=seed["member"].id, guest_count=1))
    db.commit()
    assert "/buchung/" in _link_book(client, ev).headers["location"]  # Anfrage
    assert db.query(GuestBooking).one().confirmed_at is None
    outbox.clear()

    resp = _link_book(client, ev)
    assert "Anfrage" in resp.headers["location"] or "Anfrage" in client.get(
        resp.headers["location"]
    ).text
    assert "/buchung/" not in resp.headers["location"]
    db.expire_all()
    assert db.query(GuestBooking).count() == 1
    assert outbox == []  # weder zweite Super-Mail noch Bestätigung


def test_other_address_and_other_event_still_bookable(client, db, seed, ev, outbox):
    assert "/buchung/" in _link_book(client, ev).headers["location"]
    assert "/buchung/" in _link_book(client, ev, "zwei@example.com").headers["location"]
    assert db.query(GuestBooking).count() == 2


def test_admin_cannot_add_same_address_twice(client, db, ev, outbox):
    _link_book(client, ev)
    resp = _admin_book(client, ev, "gast@example.com", name="Nochmal")
    assert "bereits" in resp.headers["location"]
    assert "mt=error" in resp.headers["location"]
    assert db.query(GuestBooking).count() == 1
