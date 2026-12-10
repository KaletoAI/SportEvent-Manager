"""scripts/adjust_settled_event.py: Teilnehmer eines abgerechneten Termins
nachträglich korrigieren, ohne die eingefrorenen Anteile zu ändern."""

import importlib.util
from decimal import Decimal
from pathlib import Path

import pytest

from app import services
from app.database import SessionLocal
from app.models.models import Booking, GuestBooking, Payment

_path = Path(__file__).resolve().parent.parent / "scripts/adjust_settled_event.py"
_spec = importlib.util.spec_from_file_location("adjust_settled_event", _path)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


@pytest.fixture
def settled(db, seed):
    """Vergangener Termin: Anna + Sina + Link-Gast → 3 Teilnehmer,
    Mitglied 8/3 = 2,67 €, Gast 10/3 = 3,33 €; abgerechnet."""
    event = seed["past_event"]
    db.add_all([
        Booking(event_id=event.id, member_id=seed["member"].id),
        Booking(event_id=event.id, member_id=seed["super_member"].id),
        GuestBooking(event_id=event.id, name="Lukas", email="l@example.com", count=1),
    ])
    db.commit()
    services.settle_event(db, event)
    db.refresh(seed["member"])
    db.refresh(seed["super_member"])
    assert seed["member"].credit == Decimal("17.33")
    assert seed["super_member"].credit == Decimal("-2.67")
    return seed


def _charges(db, event_id):
    return {
        p.member_id: p
        for p in db.query(Payment).filter(Payment.event_id == event_id).all()
    }


def test_remove_and_add_guest(db, settled):
    event, anna, sina = settled["past_event"], settled["member"], settled["super_member"]
    lines = script.adjust(db, event.id, [anna.id], {sina.id: 1})
    db.commit()
    db.expire_all()

    assert any("Anna" in line and "entfernen" in line for line in lines)
    assert db.query(Booking).filter_by(event_id=event.id, member_id=anna.id).count() == 0
    charges = _charges(db, event.id)
    assert anna.id not in charges
    assert anna.credit == Decimal("20.00")

    assert charges[sina.id].amount == Decimal("-6.00")
    assert charges[sina.id].note.endswith("(+1 Gäste)")
    assert sina.credit == Decimal("-6.00")
    assert db.query(Booking).filter_by(event_id=event.id, member_id=sina.id).one().guest_count == 1

    assert event.settled_participants == 3
    assert event.settled_member_share == Decimal("2.67")
    assert event.settled_guest_share == Decimal("3.33")
    assert services.count_booked(db, event.id) == 3


def test_participant_mismatch_aborts(db, settled):
    event, anna = settled["past_event"], settled["member"]
    with pytest.raises(ValueError, match="Teilnehmerzahl wäre 2"):
        script.adjust(db, event.id, [anna.id], {})
    db.rollback()
    db.expire_all()
    assert anna.id in _charges(db, event.id)
    assert anna.credit == Decimal("17.33")
    assert services.count_booked(db, event.id) == 3


def test_unsettled_event_refused(db, seed):
    event = seed["past_event"]
    db.add(Booking(event_id=event.id, member_id=seed["member"].id))
    db.commit()
    with pytest.raises(ValueError, match="nicht abgerechnet"):
        script.adjust(db, event.id, [seed["member"].id], {})


def test_member_without_booking_refused(db, settled):
    with pytest.raises(ValueError, match="keine Buchung"):
        script.adjust(db, settled["past_event"].id, [settled["outsider"].id], {})


def test_main_without_apply_changes_nothing(db, settled, capsys):
    event, anna, sina = settled["past_event"], settled["member"], settled["super_member"]
    rc = script.main([event.id, "--remove", anna.id, "--guests", f"{sina.id}=1"], SessionLocal)
    assert rc == 0
    assert "Nur Anzeige" in capsys.readouterr().out
    db.expire_all()
    assert anna.credit == Decimal("17.33")
    assert sina.credit == Decimal("-2.67")
    assert len(_charges(db, event.id)) == 2


def test_main_apply(db, settled):
    event, anna, sina = settled["past_event"], settled["member"], settled["super_member"]
    rc = script.main(
        [event.id, "--remove", anna.id, "--guests", f"{sina.id}=1", "--apply"], SessionLocal
    )
    assert rc == 0
    db.expire_all()
    assert anna.credit == Decimal("20.00")
    assert sina.credit == Decimal("-6.00")


def test_main_error_exit_code(db, settled, capsys):
    rc = script.main([settled["past_event"].id, "--remove", settled["member"].id], SessionLocal)
    assert rc == 1
    assert "Teilnehmerzahl" in capsys.readouterr().err
