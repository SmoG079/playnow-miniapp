from datetime import timedelta
import pytest
from fastapi import HTTPException
from app.api.v1 import tournaments as api
from app.models.models import User, Tournament, TournamentRegistration, TournamentRegStatus
from app.schemas.tournament import RegistrationCommand, DrawCommand, DrawAdjustCommand, ReasonCommand, TournamentConfig
from app.services import tournament_lifecycle as life
from tests.test_tournaments import db, event

@pytest.mark.asyncio
async def test_checkin_permissions_window_idempotency_and_draw_gate(db, monkeypatch):
    tid, owner = await event(db, 2, TournamentConfig(checkin_required=True))
    regs = []
    for uid in ('2','3'):
        result = await api.register_tournament(tid, RegistrationCommand(), await db.get(User,uid), db)
        regs.append(await db.get(TournamentRegistration,result['registration_id']))
    t = await db.get(Tournament,tid)
    assert not (await api.get_tournament(tid, owner, db))["can_draw_early"]
    with pytest.raises(HTTPException) as e:
        await api.check_in(tid,regs[0].id,await db.get(User,'2'),db)
    assert e.value.status_code == 409
    monkeypatch.setattr(life,'now',lambda:t.start_time-timedelta(minutes=30))
    with pytest.raises(HTTPException) as e:
        await api.check_in(tid,regs[0].id,await db.get(User,'4'),db)
    assert e.value.status_code == 403
    await api.close_registration(tid,owner,db)
    with pytest.raises(HTTPException) as e:
        await api.create_draw(tid,DrawCommand(idempotency_key='attendance-gate'),owner,db)
    assert e.value.status_code == 409 and '签到' in e.value.detail
    first = await api.check_in(tid,regs[0].id,await db.get(User,'2'),db)
    assert await api.check_in(tid,regs[0].id,owner,db) == first
    assert regs[0].checked_in_by == '2'
    monkeypatch.setattr(life, 'now', lambda: t.end_time + timedelta(minutes=1))
    await api.check_in(tid,regs[1].id,owner,db)
    assert regs[1].checked_in_by == owner.id
    assert (await api.get_tournament(tid,owner,db))['unchecked_count'] == 0
    result = await api.create_draw(tid, DrawCommand(idempotency_key='attendance-gate'), owner, db)
    assert result['version'] == 1 and result['overflows']
    detail = await api.get_tournament(tid, owner, db)
    positions = detail['draw_positions']
    positions[0]['team_id'], positions[1]['team_id'] = positions[1]['team_id'], positions[0]['team_id']
    adjusted = await api.adjust_draw(tid, DrawAdjustCommand(expected_version=1,
        idempotency_key='late-adjustment', reason='晚到签到后调位', positions=positions), owner, db)
    assert adjusted['version'] == 2
    t.status='finished'
    with pytest.raises(HTTPException): await api.check_in(tid,regs[0].id,owner,db)

@pytest.mark.asyncio
async def test_overlap_warns_but_allows_registration_and_adjacent_is_clear(db):
    tid, owner=await event(db,2)
    other,_=await event(db,2)
    first=await db.get(Tournament,tid); second=await db.get(Tournament,other)
    second.start_time=first.start_time; second.end_time=first.end_time
    guest=await db.get(User,'2')
    await api.register_tournament(tid,RegistrationCommand(),guest,db)
    assert [r['id'] for r in await api.registration_conflicts(other,guest,db)]==[tid]
    await api.register_tournament(other,RegistrationCommand(),guest,db)
    second.start_time=first.end_time;second.end_time=first.end_time+timedelta(hours=1)
    assert await api.registration_conflicts(other,guest,db)==[]

@pytest.mark.asyncio
async def test_full_legacy_event_draws_without_checkin_or_manual_close(db, monkeypatch):
    tid, owner = await event(db, 8)
    t = await db.get(Tournament, tid)
    assert t.config["checkin_required"] is False
    t.config = {key: value for key, value in t.config.items() if key != "checkin_required"}
    registrations = []
    for uid in range(2, 10):
        user = await db.get(User, str(uid))
        result = await api.register_tournament(tid, RegistrationCommand(), user, db)
        registrations.append(await db.get(TournamentRegistration, result["registration_id"]))
    last = registrations[-1]
    last.payment = "pending"
    last.status = TournamentRegStatus.registered
    req = DrawCommand(idempotency_key="full-without-attendance")
    monkeypatch.setattr(life, "now", lambda: life.cancellation_deadline(t))
    detail = await api.get_tournament(tid, owner, db)
    assert not detail["checkin_required"] and not detail["checkin_open"]
    assert not detail["can_draw_early"] and detail["unchecked_count"] == 0
    with pytest.raises(HTTPException, match="冻结名单"):
        await api.create_draw(tid, req, owner, db)
    assert not t.roster_frozen

    for reg in registrations:
        reg.payment = "paid"
        reg.status = TournamentRegStatus.confirmed
    assert (await api.get_tournament(tid, owner, db))["can_draw_early"]
    assert not (await api.get_tournament(tid, None, db))["can_draw_early"]
    with pytest.raises(HTTPException, match="未启用签到"):
        await api.check_in(tid, last.id, owner, db)

    result = await api.create_draw(tid, req, owner, db)
    assert result["version"] == 1
    assert t.registration_closed and t.roster_frozen
    assert all(reg.payment == "paid" and reg.checked_in_at is None for reg in registrations)
    assert await api.create_draw(tid, req, owner, db) == {"version": 1}

@pytest.mark.asyncio
@pytest.mark.parametrize("custom_hours", [None, 3])
async def test_first_draw_unlocks_at_self_service_cancellation_deadline(db, monkeypatch, custom_hours):
    tid, owner = await event(db, 2)
    event_row = await db.get(Tournament, tid)
    player = await db.get(User, "2")
    reg = await api.register_tournament(tid, RegistrationCommand(), player, db)
    await api.register_tournament(tid, RegistrationCommand(), await db.get(User, "3"), db)
    if custom_hours is not None:
        event_row.cancellation_deadline = event_row.start_time - timedelta(hours=custom_hours)
    else:
        event_row.cancellation_deadline = None  # A legacy event uses the same one-hour fallback.
    deadline = event_row.start_time - timedelta(hours=custom_hours or 1)
    monkeypatch.setattr(life, "now", lambda: deadline - timedelta(seconds=1))
    req = DrawCommand(idempotency_key="respect-refund-cutoff")
    detail = await api.get_tournament(tid, owner, db)
    assert detail["draw_locked_until"] == detail["cancellation_deadline"] == deadline
    with pytest.raises(HTTPException, match="退款截止"):
        await api.create_draw(tid, req, owner, db)
    assert event_row.draw_version == 0 and not event_row.roster_frozen

    monkeypatch.setattr(life, "now", lambda: deadline)
    with pytest.raises(HTTPException, match="超过自助取消截止"):
        await api.cancel_registration(tid, reg["registration_id"], ReasonCommand(reason="测试"), player, db)
    assert (await api.get_tournament(tid, owner, db))["draw_locked_until"] is None
    assert (await api.create_draw(tid, req, owner, db))["version"] == 1
