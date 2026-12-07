"""Real SQL persistence tests on disposable SQLite; MySQL row locks need separate integration."""

from datetime import datetime, timedelta
from decimal import Decimal
import pytest
import pytest_asyncio
from contextlib import asynccontextmanager
from unittest.mock import patch
from app.services import activity_ids
from sqlalchemy import BigInteger, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from fastapi import HTTPException
from app.models.models import (
    Base,
    Club,
    User,
    UserRole,
    BookingOrder,
    OrderStatus,
    TournamentRegistration,
    Tournament,
    RefundRecord,
    Notification,
)
from app.api.deps import _v
from app.schemas.tournament import *
from app.api.v1 import tournaments as api
from app.services import tournament_lifecycle as life


@compiles(BigInteger, "sqlite")
def sqlite_bigint(type_, compiler, **kw):
    return "INTEGER"


@pytest_asyncio.fixture
async def db(monkeypatch):
    @asynccontextmanager
    async def sql_only_lock():
        yield
    monkeypatch.setattr(activity_ids, "allocation_lock", sql_only_lock)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        s.add(Club(id=1, name="测试俱乐部"))
        s.add(Club(id=2, name="其他俱乐部"))
        for i in range(1, 18):
            s.add(
                User(
                    id=str(i),
                    openid=f"wx{i}",
                    nickname=f"选手{i}",
                    role=UserRole.platform_admin if i == 1 else UserRole.user,
                )
            )
        await s.commit()
        yield s
    await engine.dispose()


async def event(db, people=8, cfg=None, fee=0):
    user = await db.get(User, 1)
    req = TournamentCreate(
        address="测试网球场",
        club_id=1,
        title="测试比赛",
        start_time=datetime.utcnow() + timedelta(days=2),
        end_time=datetime.utcnow() + timedelta(days=3),
        max_participants=people,
        entry_fee=fee,
        config=cfg or TournamentConfig(),
    )
    row = await api.create_tournament(req, user, db)
    await db.commit()
    return row["id"], user


async def register(db, tid, uid, **kwargs):
    result = await api.register_tournament(
        tid, RegistrationCommand(**kwargs), await db.get(User, uid), db
    )
    # Existing bracket fixtures represent players already present at the venue.
    reg = await db.get(TournamentRegistration, result["registration_id"])
    reg.checked_in_at = life.now()
    reg.checked_in_by = str(uid)
    await db.flush()
    return result


async def draw_at_cutoff(tid, req, user, db):
    """Run draw-related fixtures once self-service cancellation has closed."""
    event = await db.get(Tournament, tid)
    at = max(life.now(), life.cancellation_deadline(event))
    with patch.object(life, "now", return_value=at):
        return await api.create_draw(tid, req, user, db)


@pytest.mark.asyncio
@pytest.mark.parametrize("third_place,overall_final,total", [
    (False, False, 10), (False, True, 11), (True, False, 12), (True, True, 13),
])
async def test_gold_silver_draw_persists_both_paths_and_group_placements(db, third_place, overall_final, total):
    config = TournamentConfig(format="gold_silver", third_place=third_place,
                              overall_final=overall_final, courts=["1", "2", "3"])
    tid, owner = await event(db, 8, config)
    for uid in range(2, 10):
        await register(db, tid, str(uid))
    await api.close_registration(tid, owner, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="gold-silver-draw", publish=True), owner, db)
    detail = await api.get_tournament(tid, owner, db)
    matches = detail["matches"]
    assert len(matches) == total and detail["rankings"] == []
    assert detail["overall_champion_id"] is None
    openers = [m for m in matches if m["round_no"] == 1]
    assert len(openers) == 4
    earliest_semifinal = min(m["scheduled_at"] for m in matches if m["round_no"] == 2)
    assert earliest_semifinal >= max(m["scheduled_end"] for m in openers)

    positions = detail["draw_positions"]
    positions[0]["team_id"], positions[1]["team_id"] = positions[1]["team_id"], positions[0]["team_id"]
    adjusted = await api.adjust_draw(tid, DrawAdjustCommand(
        expected_version=1, idempotency_key="gold-silver-adjust", reason="交换首轮签位", positions=positions,
    ), owner, db)
    assert adjusted["version"] == 2
    detail = await api.get_tournament(tid, owner, db)
    if not detail["draw_published"]:
        await api.publish_draw(tid, VersionCommand(expected_version=2), owner, db)

    async def play(match, winner):
        await api.record_result(tid, match["id"], ResultCommand(
            expected_version=2, winner_id=winner, score="6:2",
        ), owner, db)

    detail = await api.get_tournament(tid, owner, db)
    openers = [m for m in detail["matches"] if m["round_no"] == 1]
    for m in openers:
        await play(m, m["team_a_id"])

    detail = await api.get_tournament(tid, owner, db)
    for group, side in ((2, "team_a_id"), (3, "team_b_id")):
        semifinals = [m for m in detail["matches"] if m["group_no"] == group and m["round_no"] == 2]
        assert [m[id_field] for m in semifinals for id_field in ("team_a_id", "team_b_id")] == [m[side] for m in openers]
        for m in semifinals:
            await play(m, m["team_a_id"])

    detail = await api.get_tournament(tid, owner, db)
    expected = {}
    for m in (m for m in detail["matches"] if m["round_no"] == 3):
        await play(m, m["team_a_id"])
        places = expected.setdefault(m["group_no"], {})
        if m["kind"] == "third_place":
            places[3] = m["team_a_id"]
        else:
            places.update({1: m["team_a_id"], 2: m["team_b_id"]})

    silver_winner = expected[3][1]
    detail = await api.get_tournament(tid, owner, db)
    if overall_final:
        final, = [m for m in detail["matches"] if m["group_no"] == 4]
        assert (final["team_a_id"], final["team_b_id"]) == (expected[2][1], silver_winner)
        await play(final, silver_winner)
        with pytest.raises(HTTPException, match="下游"):
            await play(openers[0], openers[0]["team_b_id"])
    await api.finish(tid, VersionCommand(expected_version=2), owner, db)
    detail = await api.get_tournament(tid, None, db)
    assert detail["overall_rankings"] == []
    assert detail["overall_champion_id"] == (silver_winner if overall_final else None)
    for group, ranks in expected.items():
        assert {r["rank"]: r["team_id"] for r in detail["rankings"] if r["group_no"] == group} == ranks
    history = await api.get_draw(tid, 2, None, db)
    assert history["rankings"] == detail["rankings"]
    assert history["overall_champion_id"] == detail["overall_champion_id"]


@pytest.mark.asyncio
async def test_gold_silver_doubles_allow_seven_teams_and_keep_byes_after_adjustment(db):
    config = TournamentConfig(format="gold_silver", discipline="doubles", pairing="random",
                              third_place=True, overall_final=True)
    tid, owner = await event(db, 16, config)
    for uid in range(2, 16):
        await register(db, tid, str(uid))
    await api.close_registration(tid, owner, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="seven-doubles-teams"), owner, db)
    detail = await api.get_tournament(tid, owner, db)
    assert len(detail["teams"]) == 7 and all(len(team["user_ids"]) == 2 for team in detail["teams"])
    positions = detail["draw_positions"]
    empty = next(seat for seat in positions if seat["team_id"] is None)
    positions[1]["team_id"], empty["team_id"] = None, positions[1]["team_id"]
    await api.adjust_draw(tid, DrawAdjustCommand(
        expected_version=1, idempotency_key="move-opening-bye", reason="调整首轮轮空对位", positions=positions,
    ), owner, db)
    await api.publish_draw(tid, VersionCommand(expected_version=2), owner, db)
    detail = await api.get_tournament(tid, owner, db)
    bye, = [m for m in detail["matches"] if m["round_no"] == 1 and m["status"] == "bye"]
    assert bye["position"] == 0
    assert all(bye["key"] not in (m["source_a"], m["source_b"])
               for m in detail["matches"] if m["group_no"] == 3)
    assert [m["group_no"] for m in detail["matches"] if m["kind"] == "third_place"] == [2]
    assert all(m["court"] is None for m in detail["matches"] if m["kind"] == "advance")
    for _ in range(10):
        detail = await api.get_tournament(tid, owner, db)
        match = next(m for m in detail["matches"] if m["status"] == "pending" and m["team_a_id"] and m["team_b_id"])
        await api.record_result(tid, match["id"], ResultCommand(
            expected_version=2, winner_id=match["team_a_id"], score="6:2",
        ), owner, db)
    await api.finish(tid, VersionCommand(expected_version=2), owner, db)
    detail = await api.get_tournament(tid, None, db)
    assert {(r["group_no"], r["rank"]) for r in detail["rankings"]} == {(2, 1), (2, 2), (2, 3), (3, 1), (3, 2)}


@pytest.mark.asyncio
async def test_update_after_signup_resizes_teams_without_moving_registrations(db):
    config = TournamentConfig(discipline="doubles", pairing="fixed")
    tid, owner = await event(db, 12, config)
    t = await db.get(Tournament, tid)
    teams = (await api.get_tournament(tid, owner, db))["entry_teams"]
    for uid, team, seat in ((2, teams[1], 1), (3, teams[1], 2), (4, teams[-1], 1), (5, teams[-1], 2)):
        await register(db, tid, uid, entry_team_id=team["id"], entry_seat=seat)
    request = dict(club_id=t.club_id, title=t.title, address=t.address,
                   start_time=t.start_time, end_time=t.end_time)
    with pytest.raises(HTTPException) as error:
        await api.update_tournament(tid, TournamentCreate(**request, max_participants=4, config=config), owner, db)
    assert error.value.status_code == 409
    await api.close_registration(tid, owner, db)
    await api.update_tournament(tid, TournamentCreate(**request, max_participants=6,
        config=TournamentConfig(format="round_robin", discipline="doubles", pairing="fixed", match_minutes=30)), owner, db)
    detail = await api.get_tournament(tid, owner, db)
    assert detail["roster_frozen"] and detail["registration_count"] == 4
    assert detail["config"]["format"] == "round_robin"
    assert [row["position"] for row in detail["entry_teams"]] == [1, 2, 3]
    assert {row["entry_team_id"] for row in detail["registrations"]} == {teams[1]["id"], teams[-1]["id"]}
    assert {row["user_id"]: row["partner_user_id"] for row in detail["registrations"]} == {"2": "3", "3": "2", "4": "5", "5": "4"}


@pytest.mark.asyncio
async def test_group_results_produce_shared_overall_places_only_after_completion(db):
    tid, owner = await event(db, 4, TournamentConfig(format="round_robin", group_count=2))
    for uid, group in ((2, 1), (3, 1), (4, 2), (5, 2)):
        await register(db, tid, uid, requested_group=group)
    await api.close_registration(tid, owner, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="shared-places", publish=True), owner, db)
    detail = await api.get_tournament(tid, None, db)
    assert detail["overall_rankings"] == []
    first = detail["matches"][0]
    with pytest.raises(HTTPException) as error:
        await api.record_result(tid, first["id"], ResultCommand(expected_version=1,
            winner_id=first["team_a_id"], score="随便填"), owner, db)
    assert error.value.status_code == 422
    for match in detail["matches"]:
        await api.record_result(tid, match["id"], ResultCommand(expected_version=1,
            winner_id=match["team_a_id"], score="6:4 6:3"), owner, db)
    detail = await api.get_tournament(tid, None, db)
    assert [row["rank"] for row in detail["overall_rankings"]] == [1, 1, 2, 2]


@pytest.mark.asyncio
async def test_round_robin_confirmation_ranks_only_the_tied_teams(db):
    tid, owner = await event(db, 4, TournamentConfig(format="round_robin"))
    for uid in range(2, 6):
        await register(db, tid, uid)
    await api.close_registration(tid, owner, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="tie-ranking", publish=True), owner, db)
    detail = await api.get_tournament(tid, owner, db)
    a, b, c, d = [team["id"] for team in detail["teams"]]
    winners = {frozenset(pair): pair[0] for pair in [(a, b), (b, c), (c, a), (a, d), (b, d), (c, d)]}
    for match in detail["matches"]:
        winner = winners[frozenset((match["team_a_id"], match["team_b_id"]))]
        await api.record_result(tid, match["id"], ResultCommand(expected_version=1,
            winner_id=winner, score="6:4"), owner, db)
    detail = await api.get_tournament(tid, owner, db)
    assert {r["team_id"] for r in detail["rankings"] if r["tie_unresolved"]} == {a, b, c}
    await api.tie_order(tid, TieCommand(expected_version=1, group_no=1,
        team_ids=[c, a, b, d], reason="管理员确认同分排名"), owner, db)
    detail = await api.get_tournament(tid, None, db)
    assert [(r["team_id"], r["rank"]) for r in detail["rankings"]] == [(c, 1), (a, 2), (b, 3), (d, 4)]
    assert not any(r["tie_unresolved"] for r in detail["rankings"])


@pytest.mark.asyncio
async def test_six_player_bracket_privacy_idempotence_progression(db):
    tid, admin = await event(db, 6)
    for uid in range(2, 8):
        await register(db, tid, uid)
    await api.close_registration(tid, admin, db)
    req = DrawCommand(idempotency_key="stable-key", expected_version=0)
    first = await draw_at_cutoff(tid, req, admin, db)
    assert (await draw_at_cutoff(tid, req, admin, db)) == {"version": first["version"]}
    public = await api.get_tournament(tid, None, db)
    assert public["matches"] == [] and public["teams"] == []
    assert all(
        "payment" not in r and "gender" not in r for r in public["registrations"]
    )
    await api.publish_draw(tid, VersionCommand(expected_version=1), admin, db)
    detail = await api.get_tournament(tid, None, db)
    assert len(detail["teams"]) == 6
    assert sum(m["status"] == "bye" for m in detail["matches"]) == 2
    for m in detail["matches"]:
        current = (await api.get_tournament(tid, admin, db))["matches"]
        m = next(x for x in current if x["id"] == m["id"])
        if m["status"] == "pending":
            await api.record_result(
                tid,
                m["id"],
                ResultCommand(
                    expected_version=1, winner_id=m["team_a_id"], score="6:4"
                ),
                admin,
                db,
            )
    await api.finish(tid, VersionCommand(expected_version=1), admin, db)
    detail = await api.get_tournament(tid, None, db)
    assert detail["status"] == "finished"
    assert sorted(r["rank"] for r in detail["rankings"]) == [1, 2, 3, 3, 5, 5]
    assert [r["rank"] for r in detail["overall_rankings"]] == [1, 2, 3, 3, 5, 5]


@pytest.mark.asyncio
async def test_waitlist_review_and_cancellation(db):
    cfg = TournamentConfig(approval_required=True, waitlist_enabled=True)
    tid, admin = await event(db, 2, cfg)
    for uid in (2, 3, 4):
        await register(db, tid, uid)
    rows = await life.registrations(db, await life.locked_event(db, tid))
    for r in rows:
        await api.review(
            tid, r.id, ReviewCommand(reason="审核通过", approved=True), admin, db
        )
    assert [r.admission for r in rows] == ["active", "active", "waitlisted"]
    await api.cancel_registration(
        tid, rows[0].id, ReasonCommand(reason="有事退出"), await db.get(User, 2), db
    )
    assert rows[2].admission == "active"
    t = await life.locked_event(db, tid)
    assert t.current_participants == 2


@pytest.mark.asyncio
async def test_pair_invitation_and_partner_cancel(db):
    tid, admin = await event(db, 4, TournamentConfig(pairing="fixed", discipline="mixed"))
    detail = await api.get_tournament(tid, admin, db)
    first, second = detail["entry_teams"]
    await register(db, tid, 2, gender="male", entry_team_id=first["id"], entry_seat=1)
    await register(db, tid, 3, gender="female", entry_team_id=second["id"], entry_seat=2)
    u2, u3 = await db.get(User, 2), await db.get(User, 3)
    invite = {"invite_token": (await api.own(db, await life.locked_event(db, tid), u2)).invite_token}
    spot = await api.invitation_seat(tid, invite["invite_token"], u3, db)
    assert spot == {"entry_team_id": first["id"], "entry_seat": 2}
    await api.accept_invitation(tid, invite["invite_token"], u3, db)
    t = await life.locked_event(db, tid)
    r, partner = await api.own(db, t, u2), await api.own(db, t, u3)
    assert partner.partner_user_id == "2" and partner.entry_team_id == first["id"]
    assert partner.entry_seat == 2
    await api.cancel_registration(tid, r.id, ReasonCommand(reason="退出"), u2, db)
    assert partner.partner_user_id is None and partner.entry_team_id == first["id"]
    assert partner.status.value == "confirmed"
    assert r.entry_team_id is None and partner.invite_token


@pytest.mark.asyncio
async def test_payment_gate_duplicates_late_callback_and_refund(db, monkeypatch):
    settings = life.get_settings()
    monkeypatch.setattr(settings, "WX_PAY_ENABLED", True)
    monkeypatch.setattr(settings, "WX_MCH_ID", "mch")
    monkeypatch.setattr(settings, "WX_APP_ID", "app")
    tid, admin = await event(db, 2, fee=Decimal("20"))
    await register(db, tid, 2)
    t = await life.locked_event(db, tid)
    r = await api.own(db, t, await db.get(User, 2))
    o = await db.get(BookingOrder, r.order_id)
    payload = dict(
        out_trade_no=o.order_no,
        mchid="mch",
        appid="app",
        amount={"total": 2000},
        transaction_id="real-wx-tx",
    )
    # Disabling new payments must not strand a transaction already paid at WeChat.
    monkeypatch.setattr(settings, "WX_PAY_ENABLED", False)
    await life.payment_success(db, payload)
    await life.payment_success(db, payload)
    assert t.current_participants == 1 and r.payment == "paid"

    async def fake_wx_call(method, **kwargs):
        if method == "query":
            return dict(
                trade_state="SUCCESS",
                transaction_id="real-wx-tx",
                mchid="mch",
                appid="app",
                amount={"total": 2000},
            )
        return dict(
            status="PROCESSING",
            out_refund_no=kwargs["out_refund_no"],
            out_trade_no=o.order_no,
            amount={"refund": 2000},
            mchid="mch",
        )

    monkeypatch.setattr(life, "wx_call", fake_wx_call)
    await api.cancel_registration(
        tid, r.id, ReasonCommand(reason="退赛"), await db.get(User, 2), db
    )
    refund = (
        await db.execute(select(RefundRecord).where(RefundRecord.order_id == o.id))
    ).scalar_one()
    assert o.status == OrderStatus.refunding
    await life.refund_callback(
        db,
        dict(
            out_trade_no=o.order_no,
            out_refund_no=refund.out_refund_no,
            mchid="mch",
            amount={"refund": 2000},
            refund_status="ABNORMAL",
        ),
    )
    assert r.admission == "cancelled" and t.current_participants == 0
    await life.refund_callback(
        db,
        dict(
            out_trade_no=o.order_no,
            out_refund_no=refund.out_refund_no,
            mchid="mch",
            amount={"refund": 2000},
            refund_status="SUCCESS",
        ),
    )
    assert o.status == OrderStatus.refunded
    monkeypatch.setattr(settings, "WX_PAY_ENABLED", True)
    await register(db, tid, 3)
    r2 = await api.own(db, t, await db.get(User, 3))
    o2 = await db.get(BookingOrder, r2.order_id)
    r2.seat_expires_at = datetime.utcnow() - timedelta(seconds=1)
    await life.payment_success(
        db, dict(payload, out_trade_no=o2.order_no, transaction_id="late-tx")
    )
    assert (
        r2.admission == "expired"
        and o2.status == OrderStatus.refunding
        and t.current_participants == 0
    )


@pytest.mark.asyncio
async def test_rejected_refund_keeps_seat_and_notifies_organizer(db, monkeypatch):
    """A refund WeChat refuses must not cost the player their seat."""
    settings = life.get_settings()
    monkeypatch.setattr(settings, "WX_PAY_ENABLED", True)
    monkeypatch.setattr(settings, "WX_MCH_ID", "mch")
    monkeypatch.setattr(settings, "WX_APP_ID", "app")
    tid, admin = await event(db, 2, fee=Decimal("20"))
    await register(db, tid, 2)
    t = await life.locked_event(db, tid)
    r = await api.own(db, t, await db.get(User, 2))
    o = await db.get(BookingOrder, r.order_id)
    await life.payment_success(
        db,
        dict(
            out_trade_no=o.order_no,
            mchid="mch",
            appid="app",
            amount={"total": 2000},
            transaction_id="real-wx-tx",
        ),
    )

    async def insufficient(method, **kwargs):
        if method == "query":
            return dict(
                trade_state="SUCCESS",
                transaction_id="real-wx-tx",
                mchid="mch",
                appid="app",
                amount={"total": 2000},
            )
        raise RuntimeError("NOT_ENOUGH")

    monkeypatch.setattr(life, "wx_call", insufficient)
    with pytest.raises(HTTPException) as err:
        await api.cancel_registration(
            tid, r.id, ReasonCommand(reason="退赛"), await db.get(User, 2), db
        )
    assert err.value.status_code == 502 and "余额不足" in err.value.detail
    # The seat and the paid order survive; the refund record stops auto-retrying.
    assert r.admission == "active" and _v(r.status) == "confirmed"
    assert o.status == OrderStatus.paid and o.refund_status == "failed"
    record = (
        await db.execute(select(RefundRecord).where(RefundRecord.order_id == o.id))
    ).scalar_one()
    assert record.status == "failed" and record.retry_count >= settings.REFUND_MAX_RETRIES
    # The organizer is told who failed, why and which order to reconcile.
    notes = (
        await db.execute(
            select(Notification).where(Notification.user_id == admin.id)
        )
    ).scalars().all()
    assert any(
        n.title == "退款失败"
        and o.order_no in n.content
        and "余额不足" in n.content
        and "选手2" in n.content
        for n in notes
    )

    # Once the balance is topped up the same button succeeds and releases the seat.
    async def accepted(method, **kwargs):
        if method == "query":
            return dict(
                trade_state="SUCCESS",
                transaction_id="real-wx-tx",
                mchid="mch",
                appid="app",
                amount={"total": 2000},
            )
        return dict(
            status="SUCCESS",
            out_refund_no=kwargs["out_refund_no"],
            out_trade_no=o.order_no,
            amount={"refund": 2000},
            mchid="mch",
        )

    monkeypatch.setattr(life, "wx_call", accepted)
    await api.refund_registration(
        tid, r.id, ReasonCommand(reason="管理员全额退款"), admin, db
    )
    assert r.admission == "cancelled" and o.status == OrderStatus.refunded
    # The payer is told the money is back, and no stale failure text survives.
    record = (
        await db.execute(select(RefundRecord).where(RefundRecord.order_id == o.id))
    ).scalar_one()
    assert record.fail_reason is None
    refunded = (
        await db.execute(
            select(Notification).where(
                Notification.user_id == r.user_id, Notification.title == "退款成功"
            )
        )
    ).scalars().all()
    assert len(refunded) == 1 and o.order_no in refunded[0].content


@pytest.mark.asyncio
async def test_non_admin_cannot_draw_and_version_conflict(db):
    tid, admin = await event(db, 2)
    with pytest.raises(HTTPException) as err:
        await api.close_registration(tid, await db.get(User, 2), db)
    assert err.value.status_code == 403
    for uid in (2, 3):
        await register(db, tid, uid)
    await api.close_registration(tid, admin, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="initial-key"), admin, db)
    with pytest.raises(HTTPException) as err:
        await draw_at_cutoff(
            tid,
            DrawCommand(
                idempotency_key="another-key", expected_version=0, reason="调整"
            ),
            admin,
            db,
        )
    assert err.value.status_code == 409


@pytest.mark.asyncio
async def test_combination_stage_redraw_and_history(db):
    tid, admin = await event(
        db,
        8,
        TournamentConfig(format="groups_knockout", group_count=2, third_place=True),
    )
    for uid in range(2, 10):
        await register(db, tid, uid)
    await api.close_registration(tid, admin, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="combo-initial"), admin, db)
    await api.publish_draw(tid, VersionCommand(expected_version=1), admin, db)
    for m in (await api.get_tournament(tid, admin, db))["matches"]:
        await api.record_result(
            tid,
            m["id"],
            ResultCommand(
                expected_version=1,
                winner_id=min(m["team_a_id"], m["team_b_id"]),
                score="6:4",
            ),
            admin,
            db,
        )
    await draw_at_cutoff(
        tid,
        DrawCommand(
            idempotency_key="combo-knockout", expected_version=1, stage="knockout"
        ),
        admin,
        db,
    )
    detail = await api.get_tournament(tid, admin, db)
    teams = {t["id"]: t for t in detail["teams"]}
    assert len(teams) == 4
    for m in detail["matches"]:
        if m["round_no"] == 1:
            assert (
                teams[m["team_a_id"]]["origin_group"]
                != teams[m["team_b_id"]]["origin_group"]
            )
    with pytest.raises(HTTPException):
        await draw_at_cutoff(
            tid,
            DrawCommand(idempotency_key="rollback-initial", expected_version=2),
            admin,
            db,
        )
    await draw_at_cutoff(
        tid,
        DrawCommand(
            idempotency_key="redraw-knockout",
            expected_version=2,
            stage="knockout",
            reason="重新抽签",
        ),
        admin,
        db,
    )
    group_history = await api.get_draw(tid, 1, admin, db)
    assert len(group_history["matches"]) == 12
    assert group_history["overall_rankings"] == []
    await api.publish_draw(tid, VersionCommand(expected_version=3), admin, db)
    current = await api.get_draw(tid, 3, admin, db)
    for match in current["matches"]:
        latest = await api.get_draw(tid, 3, admin, db)
        side_a = next(row["team_a_id"] for row in latest["matches"] if row["id"] == match["id"])
        await api.record_result(tid, match["id"], ResultCommand(expected_version=3,
            winner_id=side_a, score="6:4"), admin, db)
    final = await api.get_draw(tid, 3, None, db)
    ranks = final["overall_rankings"]
    assert [row["rank"] for row in ranks] == [1, 2, 3, 4]
    bronze = next(row for row in final["matches"] if row["kind"] == "third_place")
    assert ranks[2]["team_id"] == bronze["winner_id"]


@pytest.mark.asyncio
async def test_schedule_conflict_and_downstream_reset(db):
    tid, admin = await event(db, 4)
    for uid in range(2, 6):
        await register(db, tid, uid)
    await api.close_registration(tid, admin, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="schedule-test"), admin, db)
    await api.publish_draw(tid, VersionCommand(expected_version=1), admin, db)
    ms = (await api.get_tournament(tid, admin, db))["matches"]
    with pytest.raises(HTTPException):
        await api.schedule_match(
            tid,
            ms[1]["id"],
            ScheduleCommand(
                expected_version=1,
                court=ms[0]["court"],
                start_time=ms[0]["scheduled_at"],
            ),
            admin,
            db,
        )
    last_semi = max((m for m in ms if m["round_no"] == 1), key=lambda m: m["scheduled_at"])
    final = next(m for m in ms if m["round_no"] == 2)
    final_start = last_semi["scheduled_at"] + timedelta(minutes=5)
    command = ScheduleCommand(expected_version=1, court=last_semi["court"], start_time=final_start)
    assert (await api.schedule_match(tid, final["id"], command, admin, db))["duration_adjusted"]
    with pytest.raises(HTTPException, match="前置比赛"):
        await api.schedule_match(tid, final["id"], command.model_copy(update={"start_time":last_semi["scheduled_at"]}), admin, db)
    for m in ms:
        fresh = next(
            x
            for x in (await api.get_tournament(tid, admin, db))["matches"]
            if x["id"] == m["id"]
        )
        await api.record_result(
            tid,
            m["id"],
            ResultCommand(
                expected_version=1, winner_id=fresh["team_a_id"], score="6:0"
            ),
            admin,
            db,
        )
    with pytest.raises(HTTPException):
        await api.reset_result(
            tid,
            ms[0]["id"],
            ResultCommand(expected_version=1, reason="纠错"),
            admin,
            db,
        )
    await api.reset_result(
        tid,
        ms[-1]["id"],
        ResultCommand(expected_version=1, reason="先撤销决赛"),
        admin,
        db,
    )
    await api.reset_result(
        tid, ms[0]["id"], ResultCommand(expected_version=1, reason="纠错"), admin, db
    )
    final = next(
        x
        for x in (await api.get_tournament(tid, admin, db))["matches"]
        if x["id"] == ms[-1]["id"]
    )
    assert final["team_a_id"] is None


@pytest.mark.asyncio
async def test_manual_schedule_allows_short_intervals_and_rejects_same_start(db):
    cfg = TournamentConfig(format="round_robin", match_minutes=45)
    tid, admin = await event(db, 3, cfg)
    for uid in range(2, 5):
        await register(db, tid, uid)
    await api.close_registration(tid, admin, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="manual-short-interval", publish=True), admin, db)
    first, second, _ = (await api.get_tournament(tid, admin, db))["matches"]
    start = first["scheduled_at"]
    court = first["court"]
    second_start = start + timedelta(minutes=5)
    command = ScheduleCommand(expected_version=1, court=court, start_time=second_start)
    assert (await api.schedule_match(tid, second["id"], command, admin, db))["duration_adjusted"]
    rows = (await api.get_tournament(tid, admin, db))["matches"]
    assert rows[0]["scheduled_end"] == rows[1]["scheduled_at"] == second_start
    with pytest.raises(HTTPException, match="同一时间"):
        await api.schedule_match(tid, second["id"], command.model_copy(update={"start_time":start}), admin, db)
    earlier = start + timedelta(minutes=2)
    assert (await api.schedule_match(tid, first["id"], command.model_copy(update={"start_time":earlier}), admin, db))["duration_adjusted"]
    first = (await api.get_tournament(tid, admin, db))["matches"][0]
    assert first["scheduled_at"] == earlier and first["scheduled_end"] == second_start


@pytest.mark.asyncio
async def test_paid_capacity_identity_and_placeholder_rejection(db, monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setattr("app.api.v1.bookings.check_rate_limit", AsyncMock())
    monkeypatch.setattr(life.get_settings(), "WX_PAY_ENABLED", True)
    tid, admin = await event(db, 2, fee=20)
    for uid in (2, 3):
        await register(db, tid, uid)
    with pytest.raises(HTTPException):
        await register(db, tid, 4)
    r = await api.own(db, await life.locked_event(db, tid), await db.get(User, 2))
    o = await db.get(BookingOrder, r.order_id)
    with pytest.raises(HTTPException):
        await life.payment_success(
            db,
            dict(
                out_trade_no=o.order_no,
                mchid="wrong",
                appid="wrong",
                amount={"total": 1},
                transaction_id="wrong",
            ),
        )
    assert o.status == OrderStatus.pending
    from app.api.v1.bookings import pay_booking

    with pytest.raises(HTTPException):
        await pay_booking(o.id, await db.get(User, 2), db)


@pytest.mark.asyncio
async def test_default_payment_gate_and_mixed_gender_capacity(db, monkeypatch):
    monkeypatch.setattr(life.get_settings(), "WX_PAY_ENABLED", False)
    paid, admin = await event(db, 2, fee=20)
    with pytest.raises(HTTPException) as err:
        await register(db, paid, 2)
    assert err.value.status_code == 503
    tid, admin = await event(
        db, 4, TournamentConfig(pairing="random", discipline="mixed", waitlist_enabled=True)
    )
    for uid in (2, 3, 4):
        await register(db, tid, uid, gender="male")
    await register(db, tid, 5, gender="female")
    rows = await life.registrations(db, await life.locked_event(db, tid))
    assert rows[2].admission == "waitlisted"
    await api.close_registration(tid, admin, db)
    with pytest.raises(HTTPException):
        await draw_at_cutoff(
            tid, DrawCommand(idempotency_key="unbalanced-mixed"), admin, db
        )


@pytest.mark.asyncio
async def test_shared_payment_switch_controls_detail_registration_and_prepay(db, monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from app.api.v1 import bookings

    settings = life.get_settings()
    assert bookings.settings is settings
    wx = AsyncMock(return_value={"prepay_id":"fixture-prepay"})
    client = Mock()
    client.sign.return_value = "fixture-signature"
    monkeypatch.setattr(life, "wx_call", wx)
    monkeypatch.setattr(life, "get_wxpay", lambda: client)
    monkeypatch.setattr(settings, "WX_APP_ID", "fixture-app")
    monkeypatch.setattr(settings, "WX_PAY_ENABLED", False)
    tid, admin = await event(db, 2, fee=1)
    assert (await api.get_tournament(tid, admin, db))["prepay_enabled"] is False
    with pytest.raises(HTTPException) as denied:
        await register(db, tid, 2)
    assert denied.value.status_code == 503
    free, _ = await event(db, 2)
    await register(db, free, 3)
    wx.assert_not_awaited()

    # The single switch enables both API capability and actual WeChat prepay.
    monkeypatch.setattr(settings, "WX_PAY_ENABLED", True)
    assert (await api.get_tournament(tid, admin, db))["prepay_enabled"] is True
    await register(db, tid, 2)
    tournament = await life.locked_event(db, tid)
    user = await db.get(User, '2')
    registration = await api.own(db, tournament, user)
    result = await life.pay(db, tournament, registration, user)
    assert result["package"] == "prepay_id=fixture-prepay" and result["paySign"] == "fixture-signature"
    assert wx.await_args.kwargs["amount"] == {"total":100,"currency":"CNY"}
    assert wx.await_args.kwargs["payer"] == {"openid":user.openid}
    monkeypatch.setattr(settings, "WX_PAY_ENABLED", False)
    with pytest.raises(HTTPException) as denied:
        await life.pay(db, tournament, registration, user)
    assert denied.value.status_code == 503
    assert wx.await_count == 1


@pytest.mark.asyncio
async def test_refund_worker_verifies_response_and_dev_payment(db, monkeypatch):
    from app.services.tournament_maintenance import maintain_db

    settings = life.get_settings()
    monkeypatch.setattr(settings, "WX_PAY_ENABLED", True)
    monkeypatch.setattr(settings, "WX_MCH_ID", "mch")
    monkeypatch.setattr(settings, "WX_APP_ID", "app")
    tid, admin = await event(db, 2, fee=20)
    await register(db, tid, 2)
    r = await api.own(db, await life.locked_event(db, tid), await db.get(User, 2))
    o = await db.get(BookingOrder, r.order_id)
    o.wx_transaction_id = "dev_legacy"
    with pytest.raises(HTTPException):
        await life.request_refund(db, o, "核验")
    await life.payment_success(
        db,
        dict(
            out_trade_no=o.order_no,
            mchid="mch",
            appid="app",
            amount={"total": 2000},
            transaction_id="real-tx",
        ),
    )
    # Queue a refund the way the maintenance task expects; the worker below submits it.
    await life.request_refund(db, o, "核验退款回执")
    order_id, order_no = o.id, o.order_no
    await db.commit()

    async def wx(method, **kwargs):
        if method == "query":
            return dict(
                trade_state="SUCCESS",
                transaction_id="real-tx",
                mchid="mch",
                appid="app",
                amount={"total": 2000},
            )
        assert method == "refund"
        return dict(
            status="SUCCESS",
            out_refund_no=kwargs["out_refund_no"],
            out_trade_no=order_no,
            amount={"refund": 2000},
            mchid="mch",
        )

    monkeypatch.setattr(life, "wx_call", wx)
    assert (await maintain_db(db, settings))["errors"] == 0
    assert (await db.get(BookingOrder, order_id)).status == OrderStatus.refunded


@pytest.mark.asyncio
async def test_tournament_callback_commits_before_ack_and_is_idempotent(
    db, monkeypatch
):
    import json
    import time
    from starlette.requests import Request
    from app.api.v1 import bookings

    settings = life.get_settings()
    for field, value in [
        ("WX_PAY_ENABLED", True),
        ("WX_MCH_ID", "mch"),
        ("WX_APP_ID", "app"),
    ]:
        monkeypatch.setattr(settings, field, value)
    tid, admin = await event(db, 2, fee=20)
    await register(db, tid, 2)
    r = await api.own(db, await life.locked_event(db, tid), await db.get(User, 2))
    order_id = r.order_id
    o = await db.get(BookingOrder, order_id)
    payload = dict(
        out_trade_no=o.order_no,
        mchid="mch",
        appid="app",
        amount={"total": 2000},
        transaction_id="verified-tx",
    )

    class WX:
        def decrypt_callback(self, headers, body):
            return json.dumps(payload)

    monkeypatch.setattr(bookings, "get_wxpay", lambda: WX())

    def request():
        async def receive():
            return {
                "type": "http.request",
                "body": b'{"event_type":"TRANSACTION.SUCCESS"}',
                "more_body": False,
            }

        return Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/wx-notify",
                "headers": [
                    (b"wechatpay-timestamp", str(int(time.time())).encode()),
                    (b"wechatpay-nonce", b"same-nonce"),
                ],
            },
            receive,
        )

    assert (await bookings.wx_pay_notify(request(), db))["code"] == "SUCCESS"
    assert (await bookings.wx_pay_notify(request(), db))["code"] == "SUCCESS"
    assert (await db.get(BookingOrder, order_id)).status == OrderStatus.paid
    assert (await life.locked_event(db, tid)).current_participants == 1
    payload["transaction_id"] = "different-tx"
    with pytest.raises(HTTPException):
        await bookings.wx_pay_notify(request(), db)


@pytest.mark.asyncio
async def test_unverified_payment_requires_explicit_verification(db):
    tid, admin = await event(db, 2)
    await register(db, tid, 2)
    t = await life.locked_event(db, tid)
    r = await api.own(db, t, await db.get(User, 2))
    t.entry_fee = Decimal("20")
    r.payment = "unverified"
    await db.flush()
    public = await api.get_tournament(tid, None, db)
    assert public["registrations"] == [] and public["teams"] == []
    assert public["entry_teams"][0]["seats"][0]["participant"] is None or public["entry_teams"][1]["seats"][0]["participant"] is None
    t.config = TournamentConfig().model_dump()
    assert not life.eligible(r)
    await api.verify_legacy(
        tid, r.id, ReasonCommand(reason="管理员核对历史报名"), admin, db
    )
    assert life.eligible(r) and r.order_id is None


@pytest.mark.asyncio
async def test_tournament_orders_do_not_pollute_booking_pagination(db, monkeypatch):
    from app.api.v1.users import my_bookings
    from app.api.v1.bookings import club_orders

    monkeypatch.setattr(life.get_settings(), "WX_PAY_ENABLED", True)
    tid, admin = await event(db, 2, fee=20)
    await register(db, tid, 2)
    result = await my_bookings(
        status=None,
        order_no=None,
        page=1,
        page_size=20,
        current_user=await db.get(User, 2),
        db=db,
    )
    assert result.total == 0 and result.items == []
    result = await club_orders(1, None, 1, 20, admin, db)
    assert result.total == 0 and result.items == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "role,membership,target,allowed",
    [
        ("user", None, 1, False),
        ("user", 1, 1, False),
        ("club_admin", None, 1, False),
        ("club_admin", 1, 1, True),
        ("club_admin", 1, 2, False),
        ("platform_admin", None, 2, True),
    ],
)
async def test_only_host_admin_can_publish_and_preview_existing_club(
    db, role, membership, target, allowed
):
    from app.models.models import ClubMember, ClubMemberRole

    user = await db.get(User, 2)
    user.role = UserRole(role)
    if membership:
        db.add(
            ClubMember(club_id=membership, user_id=user.id, role=ClubMemberRole.owner)
        )
    await db.flush()
    req = TournamentCreate(
        address="测试网球场",
        club_id=target,
        title="权限测试",
        start_time=datetime.utcnow() + timedelta(days=1),
        end_time=datetime.utcnow() + timedelta(days=2),
        max_participants=2,
        config=TournamentConfig(),
    )
    if allowed:
        assert (await api.preview(req, user, db))["total_matches"] == 1
        assert (await api.create_tournament(req, user, db))["club_id"] == target
    else:
        for action in (api.preview, api.create_tournament):
            with pytest.raises(HTTPException) as err:
                await action(req, user, db)
            assert err.value.status_code == 403


@pytest.mark.asyncio
async def test_selected_groups_survive_live_redraw_and_personal_records(db):
    from app.api.v1.users import my_tournaments

    tid, admin = await event(db, 8, TournamentConfig(group_count=2))
    for uid in range(2, 10):
        await register(db, tid, uid, requested_group=1 if uid < 6 else 2)
    await api.close_registration(tid, admin, db)
    await draw_at_cutoff(
        tid, DrawCommand(idempotency_key="chosen-group-first", publish=True), admin, db
    )
    original = await api.get_tournament(tid, admin, db)
    for team in original["teams"]:
        assert team["group_no"] == (1 if int(team["user_ids"][0]) < 6 else 2)
    m = original["matches"][0]
    await api.record_result(
        tid,
        m["id"],
        ResultCommand(expected_version=1, winner_id=m["team_a_id"], score="6:4"),
        admin,
        db,
    )
    with pytest.raises(HTTPException):
        await draw_at_cutoff(
            tid,
            DrawCommand(
                idempotency_key="unsafe-new-draw",
                expected_version=1,
                reason="开始后重抽",
            ),
            admin,
            db,
        )
    await draw_at_cutoff(
        tid,
        DrawCommand(
            idempotency_key="archive-new-draw",
            expected_version=1,
            reason="开始后调整签表",
            archive_results=True,
            publish=True,
        ),
        admin,
        db,
    )
    current = await api.get_tournament(tid, await db.get(User, 2), db)
    assert current["draw_version"] == current["published_version"] == 2
    assert all(not m["score"] for m in current["matches"])
    assert (
        next(
            x
            for x in (await api.get_draw(tid, 1, admin, db))["matches"]
            if x["id"] == m["id"]
        )["score"]
        == "6:4"
    )
    records = await my_tournaments(1, 20, await db.get(User, 2), db)
    assert records.total == 1 and records.items[0]["draw_version"] == 2
    personal = records.items[0]["my_draw"]
    assert personal["group_no"] == 1
    assert {m["id"] for m in personal["matches"]}.issubset(
        {m["id"] for m in current["matches"]}
    )


@pytest.mark.asyncio
async def test_group_capacity_waitlist_and_invitation_mismatch(db):
    tid, admin = await event(
        db, 4, TournamentConfig(group_count=2, waitlist_enabled=True)
    )
    for uid in (2, 3, 4):
        await register(db, tid, uid, requested_group=1)
    rows = await life.registrations(db, await life.locked_event(db, tid))
    assert rows[2].admission == "waitlisted"
    await api.cancel_registration(
        tid, rows[0].id, ReasonCommand(reason="退出"), await db.get(User, 2), db
    )
    assert rows[2].admission == "active"
    with pytest.raises(HTTPException):
        await api.select_group(
            tid, RegistrationCommand(requested_group=3), await db.get(User, 3), db
        )
    doubles, admin = await event(
        db, 8, TournamentConfig(group_count=2, pairing="random", discipline="doubles")
    )
    for uid, g in ((2, 1), (3, 2)):
        await register(db, doubles, uid, requested_group=g)
    # Individual pairing preferences are no longer accepted by the API.
    with pytest.raises(ValueError):
        RegistrationCommand(pairing="fixed")


@pytest.mark.asyncio
async def test_auto_players_fill_selected_mixed_groups(db):
    tid, admin = await event(db, 8, TournamentConfig(group_count=2, pairing="random", discipline="mixed"))
    for uid, g, gender in (
        (2, 1, "male"),
        (3, 1, "female"),
        (4, 2, "male"),
        (5, 2, "female"),
        (6, 0, "male"),
        (7, 0, "female"),
        (8, 0, "male"),
        (9, 0, "female"),
    ):
        await register(db, tid, uid, requested_group=g, gender=gender)
    await api.close_registration(tid, admin, db)
    await draw_at_cutoff(
        tid, DrawCommand(idempotency_key="mixed-group-fill", publish=True), admin, db
    )
    detail = await api.get_tournament(tid, admin, db)
    for team in detail["teams"]:
        if "2" in team["user_ids"] or "3" in team["user_ids"]:
            assert team["group_no"] == 1
        if "4" in team["user_ids"] or "5" in team["user_ids"]:
            assert team["group_no"] == 2
    assert len(detail["teams"]) == 4


@pytest.mark.asyncio
async def test_provisional_real_opponents_are_not_formal_draws(db):
    from app.api.v1.users import my_tournaments
    from app.models.models import TournamentDraw

    tid, admin = await event(db, 4)
    for uid in (2, 3, 4, 5):
        await register(db, tid, uid)
    detail = await api.get_tournament(tid, await db.get(User, 2), db)
    provisional = detail["participant_preview"]
    assert provisional and detail["published_version"] == 0 and detail["matches"] == []
    assert set(uid for team in provisional["teams"] for uid in team["user_ids"]) == {"2", "3", "4", "5"}
    assert (
        not (
            await db.execute(
                select(TournamentDraw).where(TournamentDraw.tournament_id == tid)
            )
        )
        .scalars()
        .all()
    )
    records = await my_tournaments(1, 20, await db.get(User, 2), db)
    assert records.items[0]["provisional"] and records.items[0]["my_draw"]["matches"]
    await api.close_registration(tid, admin, db)
    await draw_at_cutoff(
        tid, DrawCommand(idempotency_key="formal-from-preview", publish=True), admin, db
    )
    records = await my_tournaments(1, 20, await db.get(User, 2), db)
    assert not records.items[0]["provisional"] and records.items[0]["draw_version"] == 1

@pytest.mark.asyncio
async def test_personal_tournament_without_club_supports_listing_management_and_payment_order(db, monkeypatch):
    monkeypatch.setattr(life.get_settings(), "WX_PAY_ENABLED", True)
    creator = await db.get(User, '2')
    req = TournamentCreate(title='个人地图比赛', address='地图选点球场', city='南京市', latitude=32.06, longitude=118.76,
        start_time=datetime.utcnow()+timedelta(days=2), end_time=datetime.utcnow()+timedelta(days=3),
        max_participants=4, entry_fee=10, config=TournamentConfig())
    await api.preview(req, creator, db)
    row = await api.create_tournament(req, creator, db)
    assert row['club_id'] is None
    detail = await api.get_tournament(row['id'], creator, db)
    assert detail['club_name'] is None and detail['can_manage']
    await api.admin(db, await db.get(Tournament, row['id']), creator)
    with pytest.raises(HTTPException) as denied:
        await api.admin(db, await db.get(Tournament, row['id']), await db.get(User, '3'))
    assert denied.value.status_code == 403
    from app.services.activity_discovery import list_activities
    result = await list_activities(activity_type='tournament',city='南京市', sort_by='created', lat=None, lng=None, page=1, page_size=20, db=db)
    assert row['id'] in [r['id'] for r in result['items']]
    await register(db, row['id'], '3')
    registration = await db.scalar(select(TournamentRegistration).where(TournamentRegistration.tournament_id==row['id']))
    order = await db.get(BookingOrder, registration.order_id)
    assert order.club_id is None and order.business_type == 'tournament' and order.amount == 10

@pytest.mark.asyncio
async def test_linked_tournament_location_is_authoritative_and_cannot_be_removed(db):
    from app.models.models import Venue
    creator = await db.get(User, '2')
    db.add(Venue(id=100, club_id=1, name='预订球场', sport_type='tennis', price_per_hour=10,
        address='球场真实位置', city='南京市', latitude=32, longitude=118));await db.flush()
    req = TournamentCreate(title='关联球场比赛', venue_id=100, start_time=datetime.utcnow()+timedelta(days=2),
        end_time=datetime.utcnow()+timedelta(days=3), max_participants=4, config=TournamentConfig())
    row = await api.create_tournament(req, creator, db)
    req.address='不能覆盖的假地址';req.latitude=1;req.longitude=1
    await api.update_tournament(row['id'], req, creator, db)
    detail = await api.get_tournament(row['id'], creator, db)
    assert detail['address']=='球场真实位置' and detail['latitude']==32 and detail['longitude']==118
    req.venue_id=None
    with pytest.raises(HTTPException) as denied:
        await api.update_tournament(row['id'], req, creator, db)
    assert denied.value.status_code==409


@pytest.mark.asyncio
async def test_personal_organizer_profile_uses_creator_account_in_detail_and_cards(db):
    creator = await db.get(User, '2')
    creator.nickname = '个人主办真实昵称'; creator.avatar_url = 'https://example.test/avatar.png'
    req = TournamentCreate(title='个人资料展示',address='地图地点',start_time=datetime.utcnow()+timedelta(days=2),
        end_time=datetime.utcnow()+timedelta(days=3),max_participants=4,contact_name='不应替代用户昵称')
    created = await api.create_tournament(req,creator,db)
    detail = await api.get_tournament(created['id'],creator,db)
    assert detail['organizer_nickname'] == creator.nickname and detail['organizer_avatar'] == creator.avatar_url
    rows = (await db.execute(api.discovery_query().where(Tournament.id == created['id']))).all()
    card = (await api.discovery_items(db,rows))[0]
    assert card['club_id'] is None and card['organizer_nickname'] == creator.nickname and card['organizer_avatar'] == creator.avatar_url
    profile = (await api.organizer_profiles(db,[created['id']]))[created['id']]
    assert set(profile) == {'organizer_nickname','organizer_avatar','club_avatar'}


@pytest.mark.asyncio
async def test_organizer_assignment_controls_contact_reviews_and_published_records(db,monkeypatch):
    from app.api.v1 import messages, users
    from unittest.mock import AsyncMock
    monkeypatch.setattr(messages,'check_rate_limit',AsyncMock())
    creator=await db.get(User,'2');host=await db.get(User,'3')
    req=TournamentCreate(title='主办归属',address='真实地点',start_time=datetime.utcnow()+timedelta(days=2),end_time=datetime.utcnow()+timedelta(days=3),max_participants=4)
    row=await api.create_tournament(req,creator,db)
    t=await db.get(Tournament,row['id']);assert t.user_id==creator.id
    t.user_id=host.id;await db.commit()
    detail=await api.get_tournament(t.id,host,db)
    assert detail['organizer_user_id']==host.id and detail['organizer_nickname']==host.nickname and detail['can_review']
    with pytest.raises(HTTPException):await api.admin(db,t,creator)
    await api.admin(db,t,host)
    records=await users.my_activities(kind='tournament',relation='published',phase='all',keyword='',page=1,page_size=20,current_user=host,db=db)
    assert any(item['id']==t.id for item in records.items)
    await register(db,t.id,creator.id)
    with pytest.raises(HTTPException, match="活动管理方"):
        await messages.contact(messages.ContactActivity(activity_id=t.id,target_user_id=host.public_id),creator,db)
    contact=await messages.contact(messages.ContactActivity(activity_id=t.id,target_user_id=creator.public_id),host,db)
    assert contact['peer']['nickname']==creator.nickname

@pytest.mark.asyncio
async def test_acceptance_creation_requires_host_permission(db):
    tid, owner = await event(db)
    t = await db.get(Tournament, tid)
    req = TournamentCreate(address="测试场地", club_id=1, title="无权比赛", start_time=t.start_time, end_time=t.end_time, max_participants=8, config=TournamentConfig())
    for uid in ('2', '3'):
        with pytest.raises(HTTPException) as exc:
            await api.create_tournament(req, await db.get(User, uid), db)
        assert exc.value.status_code == 403
    req.club_id = None
    assert (await api.create_tournament(req, await db.get(User, '2'), db))['club_id'] is None

@pytest.mark.asyncio
async def test_acceptance_finished_cancel_is_rejected_and_full_flag(db):
    tid, owner = await event(db, 2)
    for uid in (2, 3):
        await register(db, tid, uid)
    assert (await api.get_tournament(tid, owner, db))['can_register'] is False
    with pytest.raises(HTTPException) as exc:
        await register(db, tid, 4)
    assert exc.value.status_code == 409
    t = await db.get(Tournament, tid)
    t.status = 'finished'
    with pytest.raises(HTTPException) as exc:
        await api.cancel_event(tid, ReasonCommand(reason='验收取消'), owner, db)
    assert exc.value.status_code == 409
    assert t.status == 'finished'


@pytest.mark.asyncio
async def test_contact_details_are_limited_to_the_organiser_side(db):
    tid, owner = await event(db)
    await register(db, tid, 2)
    player = await db.get(User, 2)
    player.phone = "13800000000"
    owner.phone = "13900000000"
    await db.flush()
    # The organiser must be able to call the players who signed up.
    as_owner = await api.get_tournament(tid, owner, db)
    me = next(r for r in as_owner["registrations"] if r["user_id"] == "2")
    assert me["user_phone"] == "13800000000"
    assert me["user_public_id"]
    # A fellow player sees the roster but never the phone numbers.
    peer = await db.get(User, 3)
    await register(db, tid, 3)
    as_peer = await api.get_tournament(tid, peer, db)
    assert all(not r.get("user_phone") for r in as_peer["registrations"])
    # The organiser's own number is only handed to signed-in viewers.
    assert as_peer["organizer_phone"] == "13900000000"
    assert as_peer["organizer_public_id"]
    assert (await api.get_tournament(tid, None, db))["organizer_phone"] is None
