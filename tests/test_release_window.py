"""Vorlauf-Modus: Termine werden für Mitglieder erst N Tage vorher buchbar
(Abo-Standard, pro Mitglied überschreibbar; Zusatztermine sofort; Gäste
nie vor den Mitgliedern)."""

from datetime import date, time, timedelta
from decimal import Decimal

from sqlalchemy import create_engine

from app import clock
from app.models.models import Booking, Event, GuestBooking, Member, WaitlistEntry
from app.schema_upgrade import upgrade
from tests.conftest import admin_login, get_csrf, member_login


def _event(db, sub, days, **kw):
    ev = Event(
        subscription_id=sub.id,
        date=date.today() + timedelta(days=days),
        start_time=time(19, 0),
        end_time=time(21, 0),
        max_participants=kw.pop("max_participants", 4),
        min_participants=1,
        abo_budget=Decimal("8.00"),
        normal_budget=Decimal("10.00"),
        **kw,
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


def _rolling(db, sub, days=14):
    sub.release_mode = "rolling"
    sub.release_days_ahead = days
    db.commit()


def _book(client, csrf, ev, guests=0):
    return client.post(
        f"/member/event/{ev.id}/book",
        data={"csrf_token": csrf, "guest_count": guests},
        follow_redirects=False,
    )


def _booked(db, ev, member):
    db.expire_all()
    return (
        db.query(Booking)
        .filter(Booking.event_id == ev.id, Booking.member_id == member.id)
        .first()
        is not None
    )


def test_defaults(seed):
    assert seed["sub"].release_mode == "all"
    assert seed["sub"].release_days_ahead == 14
    assert seed["member"].release_days_ahead is None


def test_mode_all_books_far_event(client, db, seed):
    ev = _event(db, seed["sub"], 60)
    csrf = member_login(client)
    _book(client, csrf, ev)
    assert _booked(db, ev, seed["member"])


def test_rolling_blocks_outside_window(client, db, seed):
    sub = seed["sub"]
    _rolling(db, sub)
    far, edge, near = _event(db, sub, 20), _event(db, sub, 14), _event(db, sub, 5)
    csrf = member_login(client)
    resp = _book(client, csrf, far)
    assert "erst ab" in client.get(resp.headers["location"]).text
    assert not _booked(db, far, seed["member"])
    _book(client, csrf, edge)
    _book(client, csrf, near)
    assert _booked(db, edge, seed["member"])
    assert _booked(db, near, seed["member"])


def test_rolling_blocks_guests_of_member_outside_window(client, db, seed):
    _rolling(db, seed["sub"])
    far = _event(db, seed["sub"], 20)
    csrf = member_login(client)
    _book(client, csrf, far, guests=2)
    assert not _booked(db, far, seed["member"])


def test_member_override(client, db, seed):
    sub = seed["sub"]
    _rolling(db, sub)
    member = seed["member"]
    far, near = _event(db, sub, 20), _event(db, sub, 5)
    member.release_days_ahead = 30
    db.commit()
    csrf = member_login(client)
    _book(client, csrf, far)
    assert _booked(db, far, member)
    member = db.get(Member, member.id)
    member.release_days_ahead = 0
    db.commit()
    _book(client, csrf, near)
    assert not _booked(db, near, member)


def test_extra_event_always_open(client, db, seed):
    _rolling(db, seed["sub"])
    extra = _event(db, seed["sub"], 60, is_extra=True)
    csrf = member_login(client)
    _book(client, csrf, extra)
    assert _booked(db, extra, seed["member"])


def test_waitlist_blocked_outside_window(client, db, seed):
    sub = seed["sub"]
    _rolling(db, sub)
    far = _event(db, sub, 20, max_participants=1)
    db.add(Booking(event_id=far.id, member_id=seed["super_member"].id))
    db.commit()
    csrf = member_login(client)
    client.post(
        f"/member/event/{far.id}/waitlist",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    db.expire_all()
    assert db.query(WaitlistEntry).filter(WaitlistEntry.event_id == far.id).count() == 0


def test_test_date_moves_window(client, db, seed):
    sub = seed["sub"]
    _rolling(db, sub)
    far = _event(db, sub, 20)
    clock.set_override(db, date.today() + timedelta(days=10))
    db.commit()
    csrf = member_login(client)
    _book(client, csrf, far)
    assert _booked(db, far, seed["member"])


def test_dashboard_shows_bookable_from(client, db, seed):
    _rolling(db, seed["sub"])
    far = _event(db, seed["sub"], 20)
    member_login(client)
    html = client.get("/member/dashboard").text
    assert "Buchbar ab" in html
    assert f'action="/member/event/{far.id}/book"' not in html
    # seed-Termin in 3 Tagen ist freigeschaltet
    assert f'action="/member/event/{seed["event"].id}/book"' in html
    assert "14 Tage vorher" in html


def test_admin_direct_booking_bypasses(client, db, seed):
    _rolling(db, seed["sub"])
    far = _event(db, seed["sub"], 20)
    csrf = admin_login(client)
    client.post(
        f"/admin/event/{far.id}/book-member",
        data={"csrf_token": csrf, "member_id": seed["member"].id},
        follow_redirects=False,
    )
    assert _booked(db, far, seed["member"])


def test_super_gets_no_bypass(client, db, seed):
    _rolling(db, seed["sub"])
    far = _event(db, seed["sub"], 20)
    csrf = member_login(client, "sina@example.com")
    _book(client, csrf, far)
    assert not _booked(db, far, seed["super_member"])


def _guest_post(client, ev):
    csrf = get_csrf(client, f"/g/{ev.public_token}")
    return client.post(
        f"/g/{ev.public_token}/book",
        data={"csrf_token": csrf, "name": "Gast", "email": "g@example.com", "count": 1},
        follow_redirects=False,
    )


def test_guest_event_link_locked_in_rolling(client, db, seed):
    _rolling(db, seed["sub"])
    far = _event(db, seed["sub"], 20)
    page = client.get(f"/g/{far.public_token}").text
    assert "ab <strong>" in page and f'action="/g/{far.public_token}/book"' not in page
    _guest_post(client, far)
    db.expire_all()
    assert db.query(GuestBooking).filter(GuestBooking.event_id == far.id).count() == 0


def test_guest_event_link_open_in_mode_all(client, db, seed):
    far = _event(db, seed["sub"], 20)
    _guest_post(client, far)
    db.expire_all()
    assert db.query(GuestBooking).filter(GuestBooking.event_id == far.id).count() == 1


def test_abo_guest_link_uses_later_date(client, db, seed):
    sub = seed["sub"]
    db.delete(seed["event"])
    sub.guest_days_ahead = 20
    db.commit()
    _rolling(db, sub, 14)
    ev = _event(db, sub, 17)
    html = client.get(f"/g/abo/{sub.guest_token}").text
    assert f'action="/g/{ev.public_token}/book"' not in html
    assert "buchbar ab" in html


def _sub_form(sub, csrf, **extra):
    data = {
        "csrf_token": csrf,
        "name": sub.name,
        "weekday": sub.weekday,
        "start_time": "18:00",
        "duration_minutes": 120,
        "start_date": sub.start_date.isoformat(),
        "end_date": sub.end_date.isoformat(),
        "default_price": "20",
        "abo_price": "16",
        "max_participants": 4,
        "min_participants": 1,
        "cancel_hours_free": 48,
        "cancel_hours_approval": 0,
        "guest_days_ahead": 5,
    }
    data.update(extra)
    return data


def test_admin_subscription_form(client, db, seed):
    sub = seed["sub"]
    csrf = admin_login(client)
    form = client.get(f"/admin/subscription/{sub.id}/edit").text
    assert 'name="release_mode"' in form and 'name="release_days_ahead"' in form
    url = f"/admin/subscription/{sub.id}/edit"
    resp = client.post(
        url, data=_sub_form(sub, csrf, release_mode="rolling", release_days_ahead=10),
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db.refresh(sub)
    assert (sub.release_mode, sub.release_days_ahead) == ("rolling", 10)
    resp = client.post(
        url, data=_sub_form(sub, csrf, release_mode="rolling", release_days_ahead=999),
        follow_redirects=False,
    )
    assert resp.status_code == 422
    client.post(
        url, data=_sub_form(sub, csrf, release_mode="evil", release_days_ahead=3),
        follow_redirects=False,
    )
    db.refresh(sub)
    assert sub.release_mode == "all"


def _member_form(member, csrf, value):
    return {
        "csrf_token": csrf,
        "name": member.name,
        "email": member.email,
        "is_active": "true",
        "release_days_ahead": value,
    }


def test_admin_member_override_form(client, db, seed):
    member = seed["member"]
    csrf = admin_login(client)
    assert 'name="release_days_ahead"' in client.get(f"/admin/member/{member.id}/edit").text
    url = f"/admin/member/{member.id}/edit"
    client.post(url, data=_member_form(member, csrf, "30"), follow_redirects=False)
    db.refresh(member)
    assert member.release_days_ahead == 30
    for bad in ("abc", "999", "-1"):
        client.post(url, data=_member_form(member, csrf, bad), follow_redirects=False)
        db.refresh(member)
        assert member.release_days_ahead == 30
    client.post(url, data=_member_form(member, csrf, ""), follow_redirects=False)
    db.refresh(member)
    assert member.release_days_ahead is None


def test_admin_create_member_with_override(client, db, seed):
    sub = seed["sub"]
    csrf = admin_login(client)
    client.post(
        f"/admin/subscription/{sub.id}/members/new",
        data={"csrf_token": csrf, "name": "Neu", "email": "neu@example.com",
              "release_days_ahead": "21"},
        follow_redirects=False,
    )
    db.expire_all()
    m = db.query(Member).filter(Member.email == "neu@example.com").one()
    assert m.release_days_ahead == 21


def test_schema_upgrade_adds_release_columns(tmp_path):
    from app.models.models import Base

    eng = create_engine(f"sqlite:///{tmp_path}/old.db")
    Base.metadata.create_all(eng)
    with eng.begin() as conn:
        # Stand vor dem Vorlauf-Modus nachbauen
        conn.exec_driver_sql("DROP TABLE subscriptions")
        conn.exec_driver_sql(
            "CREATE TABLE subscriptions (id VARCHAR(12) PRIMARY KEY, "
            "name VARCHAR(200), abo_price NUMERIC, default_price NUMERIC, "
            "min_participants INTEGER, cancel_hours_free INTEGER, "
            "cancel_hours_approval INTEGER, payout_mode VARCHAR(10))"
        )
        conn.exec_driver_sql("INSERT INTO subscriptions (id, name) VALUES ('s1', 'x')")
        conn.exec_driver_sql("ALTER TABLE members DROP COLUMN release_days_ahead")
    upgrade(eng)
    upgrade(eng)  # idempotent
    with eng.begin() as conn:
        row = conn.exec_driver_sql(
            "SELECT release_mode, release_days_ahead FROM subscriptions"
        ).one()
        member_cols = [r[1] for r in conn.exec_driver_sql("PRAGMA table_info(members)")]
    assert tuple(row) == ("all", 14)
    assert "release_days_ahead" in member_cols


def test_override_guests_only_from_abo_window(client, db, seed):
    sub = seed["sub"]
    _rolling(db, sub)
    member = seed["member"]
    member.release_days_ahead = 30
    db.commit()
    far = _event(db, sub, 20)
    csrf = member_login(client)
    html = client.get("/member/dashboard").text
    assert f'id="guests-{far.id}"' not in html
    assert f'action="/member/event/{far.id}/book"' in html
    _book(client, csrf, far, guests=2)
    assert not _booked(db, far, member)
    _book(client, csrf, far)
    assert _booked(db, far, member)


def test_waitlist_inside_window(client, db, seed):
    sub = seed["sub"]
    _rolling(db, sub)
    near = _event(db, sub, 5, max_participants=1)
    db.add(Booking(event_id=near.id, member_id=seed["super_member"].id))
    db.commit()
    csrf = member_login(client)
    client.post(f"/member/event/{near.id}/waitlist", data={"csrf_token": csrf})
    db.expire_all()
    assert db.query(WaitlistEntry).filter(WaitlistEntry.event_id == near.id).count() == 1


def test_stale_waitlist_entry_stays_leavable(client, db, seed):
    sub = seed["sub"]
    far = _event(db, sub, 20)
    db.add(WaitlistEntry(event_id=far.id, member_id=seed["member"].id))
    db.commit()
    _rolling(db, sub)
    member_login(client)
    html = client.get("/member/dashboard").text
    assert f'action="/member/event/{far.id}/waitlist/leave"' in html


def test_guest_event_link_inside_window(client, db, seed):
    _rolling(db, seed["sub"])
    near = _event(db, seed["sub"], 5)
    _guest_post(client, near)
    db.expire_all()
    assert db.query(GuestBooking).filter(GuestBooking.event_id == near.id).count() == 1


def test_member_override_does_not_open_guest_links(client, db, seed):
    sub = seed["sub"]
    _rolling(db, sub)
    seed["member"].release_days_ahead = 60
    db.commit()
    far = _event(db, sub, 20)
    _guest_post(client, far)
    db.expire_all()
    assert db.query(GuestBooking).filter(GuestBooking.event_id == far.id).count() == 0


def test_abo_guest_link_open_after_release(client, db, seed):
    sub = seed["sub"]
    db.delete(seed["event"])
    db.commit()
    _rolling(db, sub, 14)
    ev = _event(db, sub, 4)
    html = client.get(f"/g/abo/{sub.guest_token}").text
    assert f'action="/g/{ev.public_token}/book"' in html


def test_guest_link_days_display(client, db, seed):
    sub = seed["sub"]
    sub.guest_days_ahead = 20
    db.commit()
    _rolling(db, sub, 14)
    admin_login(client)
    html = client.get(f"/admin/subscription/{sub.id}").text
    assert "buchbar ab 14 Tagen vorher wegen des Vorlaufs" in html


def test_member_form_unicode_digit_rejected(client, db, seed):
    member = seed["member"]
    csrf = admin_login(client)
    resp = client.post(
        f"/admin/member/{member.id}/edit",
        data=_member_form(member, csrf, "²"),
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db.refresh(member)
    assert member.release_days_ahead is None
    assert client.get(f"/admin/subscription/{seed['sub'].id}/members/new").status_code == 200
