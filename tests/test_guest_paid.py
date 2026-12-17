"""Bezahlt-Checkbox für Gastbuchungen: Status + Gegenbuchung beim Payee."""

from decimal import Decimal

from conftest import admin_login, member_login

from app import services
from app.database import SessionLocal
from app.models.models import GuestBooking, Member, Payment


def make_guest(db, event, name="Gustav", count=1) -> GuestBooking:
    gb = GuestBooking(event_id=event.id, name=name, email="g@example.com", count=count)
    db.add(gb)
    db.commit()
    db.refresh(gb)
    return gb


def use_member_payout(db, seed):
    """Anna (credit 20) wird Zahlungsempfängerin des Vorstreck-Modells."""
    seed["sub"].payout_mode = "member"
    seed["member"].paypal_address = "anna@pay.me"
    db.commit()


def test_admin_mark_paid_central_no_ledger(client, db, seed):
    """Zentrale Kasse: Status wird gesetzt, kein Ledger-Eintrag."""
    gb = make_guest(db, seed["event"])
    csrf = admin_login(client)
    resp = client.post(
        f"/admin/guest-booking/{gb.id}/paid",
        data={"amount": "5.00", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db.expire_all()
    gb = db.get(GuestBooking, gb.id)
    assert gb.paid_at is not None
    assert gb.paid_amount == Decimal("5.00")
    assert gb.paid_member_id is None
    assert db.query(Payment).count() == 0
    assert db.get(Member, seed["member"].id).credit == Decimal("20.00")


def test_admin_mark_paid_member_payout_counterbooks(client, db, seed):
    """Vorstreck-Modell: Guthaben des Payees sinkt um den Betrag."""
    use_member_payout(db, seed)
    gb = make_guest(db, seed["event"])
    csrf = admin_login(client)
    resp = client.post(
        f"/admin/guest-booking/{gb.id}/paid",
        data={"amount": "5.00", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db.expire_all()
    gb = db.get(GuestBooking, gb.id)
    anna = db.get(Member, seed["member"].id)
    assert gb.paid_member_id == anna.id
    assert anna.credit == Decimal("15.00")
    p = db.query(Payment).one()
    assert p.amount == Decimal("-5.00")
    assert p.event_id == seed["event"].id
    assert "Gastzahlung von Gustav" in p.note


def test_unmark_reverses_counterbooking(client, db, seed):
    use_member_payout(db, seed)
    gb = make_guest(db, seed["event"])
    csrf = admin_login(client)
    client.post(
        f"/admin/guest-booking/{gb.id}/paid",
        data={"amount": "5.00", "csrf_token": csrf},
        follow_redirects=False,
    )
    resp = client.post(
        f"/admin/guest-booking/{gb.id}/unpaid",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db.expire_all()
    gb = db.get(GuestBooking, gb.id)
    assert gb.paid_at is None
    assert gb.paid_amount is None
    assert gb.paid_member_id is None
    assert db.get(Member, seed["member"].id).credit == Decimal("20.00")
    # Fehlklick hinterlässt keine Spur: die Gegenbuchung ist wieder weg
    assert db.query(Payment).count() == 0


def test_unmark_without_original_books_storno(db, seed):
    """Altdaten: fehlt die ursprüngliche Gegenbuchung, wird storniert."""
    from app import services

    use_member_payout(db, seed)
    gb = make_guest(db, seed["event"])
    services.mark_guest_paid(db, gb, Decimal("5.00"))
    db.query(Payment).delete()
    db.commit()
    services.unmark_guest_paid(db, gb)
    notes = [p.note for p in db.query(Payment).all()]
    assert notes == ["Storno Gastzahlung von Gustav"]
    assert db.get(Member, seed["member"].id).credit == Decimal("20.00")


def test_double_mark_rejected(client, db, seed):
    use_member_payout(db, seed)
    gb = make_guest(db, seed["event"])
    csrf = admin_login(client)
    for _ in range(2):
        client.post(
            f"/admin/guest-booking/{gb.id}/paid",
            data={"amount": "5.00", "csrf_token": csrf},
            follow_redirects=False,
        )
    db.expire_all()
    # Nur eine Gegenbuchung, Guthaben nur einmal reduziert
    assert db.query(Payment).count() == 1
    assert db.get(Member, seed["member"].id).credit == Decimal("15.00")


def test_delete_paid_guest_booking_blocked(client, db, seed):
    gb = make_guest(db, seed["event"])
    csrf = admin_login(client)
    client.post(
        f"/admin/guest-booking/{gb.id}/paid",
        data={"amount": "5.00", "csrf_token": csrf},
        follow_redirects=False,
    )
    resp = client.post(
        f"/admin/guest-booking/{gb.id}/delete",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "zur%C3%BCcknehmen" in resp.headers["location"]
    db.expire_all()
    assert db.get(GuestBooking, gb.id) is not None


def test_super_member_can_mark_paid(client, db, seed):
    """Zentrale Kasse: jedes Super-Mitglied darf abhaken (keine Gegenbuchung)."""
    gb = make_guest(db, seed["event"])
    csrf = member_login(client, "sina@example.com")  # Super-Member
    resp = client.post(
        f"/member/guest-booking/{gb.id}/paid",
        data={"amount": "3.50", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db.expire_all()
    gb = db.get(GuestBooking, gb.id)
    assert gb.paid_amount == Decimal("3.50")
    assert gb.paid_member_id is None


def test_payee_super_can_mark_paid(client, db, seed):
    """Vorstreck-Modell: der Zahlungsempfänger hakt selbst ab."""
    use_member_payout(db, seed)
    seed["member"].is_super = True
    db.commit()
    gb = make_guest(db, seed["event"])
    csrf = member_login(client, "anna@example.com")
    resp = client.post(
        f"/member/guest-booking/{gb.id}/paid",
        data={"amount": "3.50", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db.expire_all()
    gb = db.get(GuestBooking, gb.id)
    assert gb.paid_amount == Decimal("3.50")
    assert db.get(Member, seed["member"].id).credit == Decimal("16.50")


def test_other_super_cannot_mark_paid_for_payee_without_selection(client, db, seed):
    """Vorstreck-Modell: ein anderes Super-Mitglied darf ohne bewusste
    Empfänger-Auswahl nicht blind das Guthaben des Vorstreckers belasten."""
    use_member_payout(db, seed)
    gb = make_guest(db, seed["event"])
    csrf = member_login(client, "sina@example.com")
    resp = client.post(
        f"/member/guest-booking/{gb.id}/paid",
        data={"amount": "3.50", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "mt=error" in resp.headers["location"]
    db.expire_all()
    assert db.get(GuestBooking, gb.id).paid_at is None
    assert db.get(Member, seed["member"].id).credit == Decimal("20.00")
    assert db.query(Payment).count() == 0


def test_other_super_can_mark_paid_to_actual_recipient_in_group(client, db, seed):
    """Zahlt ein Gast per PayPal an ein anderes Gruppenmitglied (z. B. Tom),
    kann ein Plus-Mitglied diesen tatsächlichen Empfänger verbuchen."""
    use_member_payout(db, seed)
    tom = Member(
        subscription_id=seed["sub"].id,
        email="tom@example.com",
        name="Tom",
        credit=Decimal("0.00"),
    )
    db.add(tom)
    db.commit()
    db.refresh(tom)
    gb = make_guest(db, seed["event"])

    csrf = member_login(client, "sina@example.com")
    resp = client.post(
        f"/member/guest-booking/{gb.id}/paid",
        data={"amount": "5.00", "recipient_id": tom.id, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "mt=error" not in resp.headers["location"]
    db.expire_all()
    gb = db.get(GuestBooking, gb.id)
    assert gb.paid_member_id == tom.id
    assert db.get(Member, tom.id).credit == Decimal("-5.00")
    assert db.get(Member, seed["member"].id).credit == Decimal("20.00")
    p = db.query(Payment).one()
    assert p.member_id == tom.id
    assert p.amount == Decimal("-5.00")


def test_admin_can_mark_paid_to_different_member(client, db, seed):
    """Admin kann unter ‚Bezahlt an‘ ein abweichendes Gruppenmitglied wählen."""
    use_member_payout(db, seed)
    gb = make_guest(db, seed["event"])
    sina_id = seed["super_member"].id
    csrf = admin_login(client)
    resp = client.post(
        f"/admin/guest-booking/{gb.id}/paid",
        data={"amount": "5.00", "recipient_id": sina_id, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "mt=error" not in resp.headers["location"]
    db.expire_all()
    gb = db.get(GuestBooking, gb.id)
    assert gb.paid_member_id == sina_id
    assert db.get(Member, sina_id).credit == Decimal("-5.00")
    assert db.get(Member, seed["member"].id).credit == Decimal("20.00")

    page = client.get(f"/admin/event/{seed['event'].id}")
    assert "Bezahlt an" in page.text
    assert 'data-label="Bezahlt an">Sina<' in page.text


def test_super_can_correct_wrong_recipient_via_unmark_and_remark(client, db, seed):
    """Falsch zugeordnete Gastzahlung lässt sich durch ein Plus-Mitglied
    zurücknehmen und dem tatsächlichen Empfänger neu zuordnen."""
    use_member_payout(db, seed)
    gb = make_guest(db, seed["event"])
    services.mark_guest_paid(db, gb, Decimal("5.00"))  # fälschlich bei Anna
    sina_id = seed["super_member"].id

    csrf = member_login(client, "sina@example.com")
    resp = client.post(
        f"/member/guest-booking/{gb.id}/unpaid",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "mt=error" not in resp.headers["location"]
    db.expire_all()
    assert db.get(GuestBooking, gb.id).paid_at is None
    assert db.get(Member, seed["member"].id).credit == Decimal("20.00")
    assert db.query(Payment).count() == 0

    resp = client.post(
        f"/member/guest-booking/{gb.id}/paid",
        data={"amount": "5.00", "recipient_id": sina_id, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "mt=error" not in resp.headers["location"]
    db.expire_all()
    assert db.get(GuestBooking, gb.id).paid_member_id == sina_id
    assert db.get(Member, sina_id).credit == Decimal("-5.00")


def test_participants_page_shows_bezahlt_an_column_and_prompt_for_non_payee(
    client, db, seed
):
    use_member_payout(db, seed)
    gb = make_guest(db, seed["event"])
    paid = make_guest(db, seed["event"], name="Paula")
    services.mark_guest_paid(db, paid, Decimal("5.00"))
    member_login(client, "sina@example.com")
    resp = client.get(f"/member/event/{seed['event'].id}/participants")
    assert "Bezahlt an" in resp.text
    assert f"/member/guest-booking/{gb.id}/paid" in resp.text
    assert "Empfänger wählen" in resp.text
    assert 'data-label="Bezahlt an">Anna<' in resp.text
    assert f"/member/guest-booking/{paid.id}/unpaid" in resp.text


def test_mark_paid_rejects_foreign_or_inactive_recipient(client, db, seed):
    use_member_payout(db, seed)
    inactive = Member(
        subscription_id=seed["sub"].id,
        email="inaktiv@example.com",
        name="Inaktiv",
        is_active=False,
    )
    db.add(inactive)
    db.commit()
    db.refresh(inactive)
    gb = make_guest(db, seed["event"])

    csrf = admin_login(client)
    for bad_id in (seed["outsider"].id, inactive.id, "nonexistent"):
        resp = client.post(
            f"/admin/guest-booking/{gb.id}/paid",
            data={"amount": "5.00", "recipient_id": bad_id, "csrf_token": csrf},
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "mt=error" in resp.headers["location"]
    db.expire_all()
    assert db.get(GuestBooking, gb.id).paid_at is None
    assert db.query(Payment).count() == 0


def test_central_mode_allows_central_or_member_recipient(client, db, seed):
    """Auch bei zentraler Kasse kann ein Mitglied gewählt werden, falls der
    Gast versehentlich ans Mitglied überwiesen hat; Standard bleibt zentral."""
    gb_central = make_guest(db, seed["event"], name="Clara")
    gb_member = make_guest(db, seed["event"], name="Moritz")
    csrf = admin_login(client)

    client.post(
        f"/admin/guest-booking/{gb_central.id}/paid",
        data={"amount": "4.00", "recipient_id": "central", "csrf_token": csrf},
        follow_redirects=False,
    )
    client.post(
        f"/admin/guest-booking/{gb_member.id}/paid",
        data={
            "amount": "4.00",
            "recipient_id": seed["member"].id,
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    db.expire_all()
    assert db.get(GuestBooking, gb_central.id).paid_member_id is None
    assert db.get(GuestBooking, gb_member.id).paid_member_id == seed["member"].id
    assert db.get(Member, seed["member"].id).credit == Decimal("16.00")

    page = client.get(f"/admin/event/{seed['event'].id}")
    assert 'data-label="Bezahlt an">Zentrale Kasse<' in page.text
    assert 'data-label="Bezahlt an">Anna<' in page.text


def test_regular_member_cannot_mark_paid(client, db, seed):
    gb = make_guest(db, seed["event"])
    csrf = member_login(client, "anna@example.com")
    resp = client.post(
        f"/member/guest-booking/{gb.id}/paid",
        data={"amount": "5.00", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 403
    db.expire_all()
    assert db.get(GuestBooking, gb.id).paid_at is None


def test_super_member_foreign_subscription_rejected(client, db, seed):
    """Super-Member eines anderen Abos darf fremde Gastbuchungen nicht abhaken."""
    seed["outsider"].is_super = True
    db.commit()
    gb = make_guest(db, seed["event"])
    csrf = member_login(client, "bernd@example.com")
    resp = client.post(
        f"/member/guest-booking/{gb.id}/paid",
        data={"amount": "5.00", "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "nicht%20gefunden" in resp.headers["location"]
    db.expire_all()
    assert db.get(GuestBooking, gb.id).paid_at is None


def test_admin_event_page_shows_paid_form(client, db, seed):
    gb = make_guest(db, seed["event"])
    admin_login(client)
    resp = client.get(f"/admin/event/{seed['event'].id}")
    assert resp.status_code == 200
    assert f"/admin/guest-booking/{gb.id}/paid" in resp.text
    assert "Bezahlt ✓" in resp.text


def test_participants_page_paid_form_only_for_super(client, db, seed):
    gb = make_guest(db, seed["event"])
    member_login(client, "anna@example.com")
    resp = client.get(f"/member/event/{seed['event'].id}/participants")
    assert f"/member/guest-booking/{gb.id}/paid" not in resp.text

    client.cookies.clear()
    member_login(client, "sina@example.com")
    resp = client.get(f"/member/event/{seed['event'].id}/participants")
    assert f"/member/guest-booking/{gb.id}/paid" in resp.text


def test_super_member_foreign_subscription_unmark_rejected(client, db, seed):
    use_member_payout(db, seed)
    seed["outsider"].is_super = True
    db.commit()
    gb = make_guest(db, seed["event"])
    services.mark_guest_paid(db, gb, Decimal("5.00"))
    csrf = member_login(client, "bernd@example.com")
    resp = client.post(
        f"/member/guest-booking/{gb.id}/unpaid",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert "mt=error" in resp.headers["location"]
    db.expire_all()
    assert db.get(GuestBooking, gb.id).paid_at is not None


def test_member_with_guest_payment_reference_cannot_be_deleted(client, db, seed):
    """Selbst wenn keine Payment-Zeile existiert, verhindert paid_member_id
    das endgültige Löschen des Mitglieds."""
    use_member_payout(db, seed)
    gb = make_guest(db, seed["event"])
    services.mark_guest_paid(db, gb, Decimal("5.00"), recipient=seed["super_member"])
    db.query(Payment).delete()
    db.commit()

    csrf = admin_login(client)
    resp = client.post(
        f"/admin/member/{seed['super_member'].id}/delete",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert "mt=error" in resp.headers["location"]
    db.expire_all()
    assert db.get(Member, seed["super_member"].id) is not None
