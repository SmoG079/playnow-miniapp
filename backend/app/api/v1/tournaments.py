from datetime import datetime, timedelta, date as Date
from typing import Annotated
import secrets
import random
import re
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select, func, case, or_
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.core.config import get_settings
from app.core.rate_limit import check_rate_limit
from app.api.deps import get_current_user, get_optional_user, get_club_admin, get_platform_admin, _v
from app.models.models import (
    Tournament,
    TournamentRegistration,
    TournamentRegStatus,
    TournamentDraw,
    TournamentTeam,
    TournamentTeamMember,
    TournamentMatch,
    TournamentAudit,
    BookingOrder,
    Club,
    User,
    Venue,
    TournamentStatus,
    Notification, NotificationType,
)
from app.schemas.tournament import (
    TournamentCreate,
    RegistrationCommand,
    ReasonCommand,
    ReviewCommand,
    DrawCommand, DrawAdjustCommand,
    VersionCommand,
    ResultCommand,
    UtrSubmitCommand,
    ScheduleCommand,
    TieCommand,
)
from app.services import tournament_lifecycle as life
from app.services import tournament_engine as engine
from app.services.public_identity import public_user_id
from app.services import tournament_entries as entries
from app.services import activity_ids, utr_accounts, utr_scores
from app.services.discovery import city_name, ordered
from app.api.v1.posts import haversine

router = APIRouter(prefix="/tournaments", tags=["tournaments"])


def row_dict(row, names):
    return {k: getattr(row, k) for k in names.split()}


def brief(t):
    data = row_dict(
        t,
        "id club_id city location_name latitude longitude title sport_type utr_certified level_required start_time end_time venue_id entry_fee payment_method max_participants current_participants cover_image created_at",
    )
    data["registration_deadline"] = t.registration_deadline or t.start_time
    data["registration_closed"] = t.registration_closed
    data["activity_id"] = t.id
    data["status"] = _v(t.status)
    from app.services.activity_visibility import tournament_phase
    data["phase"] = tournament_phase(t)
    return data


async def admin(db, t, user):
    if t.user_id == user.id:
        return user
    return await get_club_admin(t.club_id, user, db)


async def require_host_club(db, club_id):
    if club_id is None: return
    club = await db.get(Club, club_id)
    if not club or club.approval_status != "approved" or _v(club.status) != "active":
        raise HTTPException(422, "请选择已审核通过的主办俱乐部")


async def is_admin(db, t, user):
    if not user:
        return False
    try:
        await admin(db, t, user)
        return True
    except HTTPException:
        return False


async def own(db, t, user):
    r = (
        await db.execute(
            select(TournamentRegistration)
            .where(
                TournamentRegistration.tournament_id == t.id,
                TournamentRegistration.user_id == user.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if not r:
        raise HTTPException(404, "尚未报名")
    return r


async def draw_for(db, t, version=None):
    version = t.draw_version if version is None else version
    return (
        await db.execute(
            select(TournamentDraw).where(
                TournamentDraw.tournament_id == t.id, TournamentDraw.version == version
            )
        )
    ).scalar_one_or_none()


async def matches_for(db, d):
    if not d:
        return []
    return list(
        (
            await db.execute(
                select(TournamentMatch)
                .where(TournamentMatch.draw_id == d.id)
                .order_by(
                    TournamentMatch.group_no,
                    TournamentMatch.round_no,
                    TournamentMatch.position,
                )
            )
        )
        .scalars()
        .all()
    )


def match_dict(m):
    data = row_dict(
        m,
        "id group_no round_no position kind team_a_id team_b_id source_outcome winner_id score is_draw walkover status court scheduled_at scheduled_end",
    )
    data.update(
        key=str(m.id),
        source_a=str(m.source_a_id) if m.source_a_id else None,
        source_b=str(m.source_b_id) if m.source_b_id else None,
    )
    return data


async def teams_for(db, d):
    teams = (
        list(
            (
                await db.execute(
                    select(TournamentTeam).where(TournamentTeam.draw_id == d.id)
                )
            )
            .scalars()
            .all()
        )
        if d
        else []
    )
    members = (
        list(
            (
                await db.execute(
                    select(TournamentTeamMember).where(
                        TournamentTeamMember.draw_id == d.id
                    )
                )
            )
            .scalars()
            .all()
        )
        if d
        else []
    )
    return [
        dict(
            id=t.id,
            name=t.name,
            group_no=t.group_no,
            origin_group=t.origin_group,
            user_ids=[m.user_id for m in members if m.team_id == t.id],
        )
        for t in teams
    ]


async def rankings(db, d, matches):
    if not d:
        return []
    if is_gold_silver_draw(d):
        return engine.gold_silver_results([match_dict(m) for m in matches])[0]
    teams = await teams_for(db, d)
    result = []
    for group in sorted({t["group_no"] for t in teams}):
        ids = [t["id"] for t in teams if t["group_no"] == group]
        ms = [match_dict(m) for m in matches if m.group_no == group]
        if any(m["kind"] == "round_robin" for m in ms):
            rows = engine.standings(ids, ms, (d.tie_orders or {}).get(str(group)))
            for row in rows:
                row["group_no"] = group
            result += rows
        else:
            final_round = max(
                (m["round_no"] for m in ms if m["kind"] == "knockout"), default=1
            )
            for ident in ids:
                lost = next(
                    (
                        m
                        for m in ms
                        if m["status"] in ("completed", "bye")
                        and ident in (m["team_a_id"], m["team_b_id"])
                        and m["winner_id"] != ident
                        and m["kind"] == "knockout"
                    ),
                    None,
                )
                final = next(
                    (
                        m
                        for m in ms
                        if m["kind"] == "knockout" and m["round_no"] == final_round
                    ),
                    None,
                )
                rank = (
                    (2 ** (final_round - lost["round_no"]) + 1)
                    if lost
                    else (1 if final and final["winner_id"] == ident else None)
                )
                third = next(
                    (
                        m
                        for m in ms
                        if m["kind"] == "third_place"
                        and m["status"] in ("completed", "bye")
                    ),
                    None,
                )
                if third and ident in (third["team_a_id"], third["team_b_id"]):
                    rank = 3 if ident == third["winner_id"] else 4
                result.append(
                    dict(team_id=ident, group_no=group, rank=rank, tie_unresolved=False)
                )
    return result


def is_gold_silver_draw(draw):
    return bool(draw and ((draw.snapshot or {}).get("config") or {}).get("format") == "gold_silver")


def gold_silver_champion(draw, matches):
    if not is_gold_silver_draw(draw) or not draw.published_at:
        return None
    return engine.gold_silver_results([match_dict(m) for m in matches])[1]


def overall_rankings(t, draw, matches, ranks):
    if not draw or not draw.published_at or not matches:
        return []
    cfg = (draw.snapshot or {}).get("config") or t.config or {}
    if cfg.get("format") == "gold_silver":
        return []
    if cfg.get("format") == "groups_knockout" and draw.stage != "knockout":
        return []
    if any(m.status not in ("completed", "bye") for m in matches):
        return []
    if any(r["tie_unresolved"] or r["rank"] is None for r in ranks):
        return []
    return sorted(ranks, key=lambda r: (r["rank"], r["group_no"], r["team_id"]))


def discovery_query():
    venue_lat=case((Tournament.venue_id.is_not(None),Venue.latitude),else_=Tournament.latitude)
    venue_lng=case((Tournament.venue_id.is_not(None),Venue.longitude),else_=Tournament.longitude)
    return select(Tournament, Club.name, venue_lat, venue_lng, case((Tournament.venue_id.is_not(None),Venue.city),else_=Tournament.city)).outerjoin(Club, Tournament.club_id == Club.id).outerjoin(Venue, Tournament.venue_id == Venue.id)


async def organizer_profiles(db, ids):
    if not ids:
        return {}
    rows = (await db.execute(select(Tournament.id, User.nickname, User.avatar_url, Club.logo_image, Club.cover_image)
        .join(User, User.id == Tournament.user_id)
        .outerjoin(Club, Club.id == Tournament.club_id).where(Tournament.id.in_(ids)))).all()
    # A club's logo is its avatar; the cover is only a fallback for clubs that never uploaded one.
    return {ident: dict(organizer_nickname=nickname, organizer_avatar=avatar, club_avatar=logo or cover)
            for ident, nickname, avatar, logo, cover in rows}


async def discovery_items(db,rows,lat=None,lng=None):
    profiles = await organizer_profiles(db, [t.id for t, *_ in rows])
    # Only published results enter public discovery, including while a new draft exists.
    summaries = {}
    published_ids = [t.id for t, *_ in rows if t.published_version]
    if published_ids:
        configs = {t.id: t.config or {} for t, *_ in rows}
        singles_winners = {}
        result_rows = (await db.execute(select(TournamentDraw.tournament_id, TournamentDraw.snapshot["config"], TournamentMatch, TournamentTeam.name)
            .join(Tournament, (Tournament.id == TournamentDraw.tournament_id) & (Tournament.published_version == TournamentDraw.version))
            .join(TournamentMatch, TournamentMatch.draw_id == TournamentDraw.id)
            .outerjoin(TournamentTeam, TournamentTeam.id == TournamentMatch.winner_id)
            .where(TournamentDraw.tournament_id.in_(published_ids), TournamentDraw.published_at.is_not(None),
                   TournamentMatch.status == "completed", TournamentMatch.kind != "third_place")
            .order_by(TournamentMatch.round_no.desc(), TournamentMatch.position.desc()))).all()
        for tid, draw_config, match, winner in result_rows:
            config = draw_config or configs[tid]
            if tid in summaries or (config.get("format") == "gold_silver" and match.group_no != 4):
                continue
            discipline = config.get("discipline")
            if discipline in (None, "singles") and match.winner_id is not None:
                singles_winners[tid] = match.winner_id
            if discipline == "singles":
                winner = None
            summaries[tid] = dict(score=match.score, winner=winner, is_draw=match.is_draw, walkover=match.walkover)
        if singles_winners:
            member = TournamentTeamMember
            names = dict((await db.execute(
                select(member.team_id, func.min(User.nickname))
                .join(User, User.id == member.user_id)
                .where(member.team_id.in_(singles_winners.values()))
                .group_by(member.team_id)
                .having(func.count() == 1)
            )).all())
            for tid, team_id in singles_winners.items():
                if team_id in names:
                    summaries[tid]["winner"] = names[team_id] or "未设置昵称"
    return [dict(**{**brief(t), **profiles.get(t.id, {}), "city": actual_city, "latitude": clat, "longitude": clng,
         "address": t.address, "contact_name": t.contact_name,
         "config": {key: t.config[key] for key in ('format', 'discipline', 'pairing') if key in t.config} if t.config else None,
         "result_summary": summaries.get(t.id)},club_name=name,distance=haversine(lat,lng,
         clat,clng))
         for t,name,clat,clng,actual_city in rows]


@router.post("/preview")
async def preview(
    req: TournamentCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if req.club_id is not None:
        await get_club_admin(req.club_id, user, db)
    await require_host_club(db, req.club_id)
    if not req.config:
        raise HTTPException(422, "请选择赛制")
    count = req.max_participants // (1 if req.config.discipline == "singles" else 2)
    groups, matches = engine.build(list(range(1, count + 1)), req.config, "preview")
    engine.schedule(matches, req.config, req.start_time)
    finish = max(
        (m.get("scheduled_end", req.start_time) for m in matches),
        default=req.start_time,
    )
    knockout_preview = None
    if req.config.format == "groups_knockout":
        ids = list(
            range(1, req.config.group_count * req.config.qualifiers_per_group + 1)
        )
        playoff = engine.knockout(ids, third_place=req.config.third_place)
        engine.schedule(playoff, req.config, finish)
        finish = max((m.get("scheduled_end", finish) for m in playoff), default=finish)
        knockout_preview = dict(
            teams=[dict(id=i, name=f"晋级队伍{i}", group_no=1) for i in ids],
            matches=playoff,
        )
    return dict(
        knockout_preview=knockout_preview,
        teams=[
            dict(id=i, name=f"选手/队伍{i}", group_no=g)
            for g, ids in enumerate(groups, 1)
            for i in ids
        ],
        matches=matches,
        total_matches=sum(m.get("status") != "bye" and m["kind"] != "advance" for m in matches)
        + (
            sum(m.get("status") != "bye" for m in knockout_preview["matches"])
            if knockout_preview
            else 0
        ),
        rounds=max(m["round_no"] for m in matches if m["kind"] != "advance")
        + (
            max(m["round_no"] for m in knockout_preview["matches"])
            if knockout_preview
            else 0
        ),
        estimated_minutes=int((finish - req.start_time).total_seconds() / 60),
        overflows=finish > req.end_time,
        note="虚拟选手预览，正式签表须由管理员抽签发布",
    )


async def apply_request(db, t, req):
    if req.venue_id:
        v = await db.get(Venue, req.venue_id)
        if not v:
            raise HTTPException(422, "场地不存在")
    if req.lock_venue and not get_settings().CLUB_BOOKING_ENABLED:
        raise HTTPException(503, "平台场地预订暂未开放")
    if req.lock_venue:
        raise HTTPException(
            422, "请先通过订场流程预订场地；赛事排场不会自动锁定预约时段"
        )
    fields = req.model_dump(exclude={"config"})
    if req.utr_certified is None:
        fields.pop("utr_certified")
    elif req.utr_certified and not t.utr_certified and not utr_accounts.available():
        raise HTTPException(503, "UTR 赛事暂未开放")
    if "level_required" not in req.model_fields_set:
        fields.pop("level_required", None)
    fields["city"] = city_name(req.city)
    if req.venue_id:
        fields.update(city=v.city,latitude=v.latitude,longitude=v.longitude,address=v.address,location_name=v.name)
    for key, value in fields.items():
        setattr(t, key, value)
    if req.auto_title:
        local = req.start_time + timedelta(hours=8)
        t.title = f"{local:%Y-%m-%d} 网球比赛"
    config = req.config.model_dump() if req.config else None
    if config is not None and "checkin_required" not in req.config.model_fields_set:
        config["checkin_required"] = life.checkin_required(t)
    t.config = config
    t.cover_image = req.images[0] if req.images else req.cover_image


@router.post("")
async def create_tournament(
    req: TournamentCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if req.club_id is not None:
        await get_club_admin(req.club_id, user, db)
    await require_host_club(db, req.club_id)
    t = Tournament(id=await activity_ids.allocate_activity(db, "tournament"), user_id=user.id)
    await apply_request(db, t, req)
    db.add(t)
    await db.flush()
    await db.refresh(t)
    await entries.create(db, t)
    life.audit(db, t, user, "created", {})
    return brief(t)


@router.put("/{ident}")
async def update_tournament(
    ident: int,
    req: TournamentCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await admin(db, t, user)
    if req.club_id != t.club_id:
        raise HTTPException(422, "不可变更主办俱乐部")
    if t.draw_version or _v(t.status) in ("cancelled", "finished"):
        raise HTTPException(409, "已抽签、取消或结束的赛事不能修改配置")
    regs = await life.registrations(db, t)
    current = [r for r in regs if _v(r.status) != "cancelled"
               and r.admission not in ("cancelled", "expired", "rejected")]
    if regs and req.utr_certified is not None and req.utr_certified != t.utr_certified:
        raise HTTPException(409, "已有报名记录时不能修改 UTR 赛事选项")
    if regs and (t.entry_fee != req.entry_fee or t.payment_method != req.payment_method):
        raise HTTPException(409, "已有报名记录时不能修改费用或付款方式")
    if current:
        if req.max_participants != t.max_participants:
            if req.max_participants <= len(current):
                raise HTTPException(409, f"人数上限必须大于当前报名人数（{len(current)}人）")
            occupied = {r.entry_team_id for r in current if r.entry_team_id is not None}
            team_size = 1 if req.config.discipline == "singles" else 2
            if req.max_participants // team_size <= len(occupied):
                raise HTTPException(409, f"队伍数量必须大于当前已占位队伍数（{len(occupied)}队）")
        if t.config:
            cfg = life.config(t)
            if (cfg.discipline, cfg.pairing) != (req.config.discipline, req.config.pairing):
                raise HTTPException(409, "已有报名时不能变更单打、双打或搭档方式")
    if t.venue_id and req.venue_id != t.venue_id:
        raise HTTPException(409, "已关联球场的比赛不能变更地点")
    resize = (not t.config or req.max_participants != t.max_participants
              or life.config(t).group_count != req.config.group_count)
    if current and resize:
        await entries.resize(db, t, req.config, req.max_participants, regs)
    late_registration = (t.registration_deadline and t.registration_deadline > t.start_time
                         and (req.start_time == t.start_time or req.start_time <= life.now()))
    await apply_request(db, t, req)
    if late_registration:
        t.registration_deadline = t.end_time
    if not current:
        await entries.rebuild(db, t)
    await life.refresh_admissions(db, t)
    life.audit(db, t, user, "updated", {})
    await db.flush()
    return brief(t)


@router.get("/{ident}")
async def get_tournament(
    ident: int,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    t = await db.get(Tournament, ident)
    if not t:
        raise HTTPException(404, "赛事不存在")
    manage = await is_admin(db, t, user)
    can_review = bool(user and t.user_id == user.id)
    d = await draw_for(db, t, t.draw_version if manage else t.published_version)
    rows = (
        await db.execute(
            select(TournamentRegistration, User.nickname, User.avatar_url, User.ntrp_level, User.phone)
            .join(User, TournamentRegistration.user_id == User.id)
            .where(TournamentRegistration.tournament_id == ident)
            .order_by(TournamentRegistration.created_at)
        )
    ).all()
    regs = []
    mine = None
    for r, nick, avatar, level, phone in rows:
        public = dict(
            id=r.id,
            user_id=r.user_id,
            user_public_id=public_user_id(r.user_id),
            user_nickname=nick,
            user_avatar=avatar,
            user_ntrp_level=float(level) if level is not None else None,
            status=_v(r.status),
            checked_in_at=r.checked_in_at,
            partner_user_id=r.partner_user_id,
            requested_group=r.requested_group,
            entry_team_id=r.entry_team_id, entry_seat=r.entry_seat,
        )
        private = row_dict(
            r,
            "approval payment admission gender seat_expires_at review_reason invite_token",
        )
        if manage or (user and user.id == r.user_id):
            public.update(private)
            # Contact details stay with the organiser/admin who must reach the player.
            if manage:
                public["user_phone"] = phone
            if r.order_id:
                order = await db.get(BookingOrder, r.order_id)
                public["refund_status"] = (
                    _v(order.refund_status) if order and order.refund_status else None
                )
        if user and user.id == r.user_id:
            mine = dict(public)
            if r.order_id:
                o = await db.get(BookingOrder, r.order_id)
                mine["refund_status"] = (
                    _v(o.refund_status) if o and o.refund_status else None
                )
        if (
            manage
            or life.eligible(r)
        ):
            regs.append(public)
    matches = await matches_for(db, d)
    frozen_ids = {uid for team in await teams_for(db, d) for uid in team["user_ids"]}
    for r, nick, avatar, level, phone in rows:
        if r.user_id in frozen_ids and not any(x["user_id"] == r.user_id for x in regs):
            regs.append(
                dict(
                    id=r.id,
                    user_id=r.user_id,
                    user_nickname=nick,
                    user_avatar=avatar,
            user_ntrp_level=float(level) if level is not None else None,
                    status=_v(r.status),
            checked_in_at=r.checked_in_at,
                    partner_user_id=r.partner_user_id,
                    requested_group=r.requested_group,
                )
            )
    club = await db.get(Club, t.club_id) if t.club_id else None
    data = dict(
        **brief(t),
        club_name=club.name if club else None,
        club_city=(club.city if club else None),
        club_logo=((club.logo_image or club.cover_image) if club else None),
        **row_dict(
            t,
            "description prizes images address contact_name contact_phone lock_venue config cancellation_deadline roster_frozen",
        ),
    )
    if t.venue_id:
        venue = await db.get(Venue, t.venue_id)
        if venue:
            data.update(city=venue.city, address=venue.address, location_name=venue.name, latitude=venue.latitude, longitude=venue.longitude)
    data.update((await organizer_profiles(db, [t.id])).get(t.id, {}))
    cancellation_deadline = life.cancellation_deadline(t)
    data["cancellation_deadline"] = cancellation_deadline
    data["draw_locked_until"] = cancellation_deadline if not t.draw_version and life.now() < cancellation_deadline else None
    data["checkin_required"] = life.checkin_required(t)
    data["checkin_open"] = checkin_open(t)
    data["can_draw_early"] = bool(manage and life.can_draw_early(t, (r for r, *_ in rows)))
    data["registration_count"] = sum(
        _v(r.status) != "cancelled" and r.admission not in ("cancelled", "expired", "rejected")
        for r, *_ in rows
    )
    data["unchecked_count"] = sum(life.eligible(r) and not r.checked_in_at for r, *_ in rows) if data["checkin_required"] else 0
    data["auto_title"] = t.auto_title
    data["organizer_user_id"] = t.user_id
    data["organizer_public_id"] = public_user_id(t.user_id) if t.user_id else None
    # Players need a way to reach the organiser directly; anonymous visitors do not.
    organizer = await db.get(User, t.user_id) if (user is not None and t.user_id) else None
    data["organizer_phone"] = organizer.phone if organizer else None
    if not t.club_id:
        data["contact_phone"] = None
    data["description_template"] = t.description
    local_start = t.start_time + timedelta(hours=8)
    local_end = t.end_time + timedelta(hours=8)
    data["description"] = (
        (t.description or "")
        .replace("{{日期}}", f"{local_start:%Y-%m-%d}")
        .replace("{{时间}}", f"{local_start:%H:%M} — {local_end:%Y-%m-%d %H:%M}")
        .replace("{{地点}}", data["address"] or "")
        .replace("{{项目}}", "网球")
    )
    closed = t.registration_closed or life.now() >= min(t.registration_deadline or t.start_time, t.end_time)
    utr_status = await utr_scores.statuses(db, matches) if t.utr_certified else {}
    data.update(
        registrations=regs,
        participants=[r for r in regs if r["status"] in ("registered", "confirmed") and r.get("admission") not in ("cancelled", "expired", "rejected")],
        my_registration=mine,
        can_manage=manage,
        can_review=can_review,
        can_register=not closed and not t.roster_frozen and _v(t.status) == "open"
        and sum(r.admission == "active" and r.approval == "approved"
                and (r.seat_expires_at is None or r.seat_expires_at > life.now())
                for r, *_ in rows) < (t.max_participants or 128),
        draw_version=t.draw_version if manage else t.published_version,
        published_version=t.published_version,
        draw_stage=d.stage if d else None,
        draw_published=bool(d and d.published_at),
        teams=await teams_for(db, d),
        matches=[dict(match_dict(m), utr_sync=utr_status.get(m.id) or ({"status": "local_only"} if t.utr_certified and (m.walkover or m.is_draw) else None)) for m in matches],
        rankings=await rankings(db, d, matches),
        prepay_enabled=get_settings().WX_PAY_ENABLED,
    )
    data["overall_rankings"] = overall_rankings(t, d, matches, data["rankings"])
    data["overall_champion_id"] = gold_silver_champion(d, matches)
    entry_teams = await entries.teams(db, t)
    data["entry_teams"] = []
    for team in entry_teams:
        seats = []
        for seat_no in range(1, entries.size(t) + 1):
            member = next(((r, nick, av, level) for r, nick, av, level, _phone in rows
                           if r.entry_team_id == team.id and r.entry_seat == seat_no), None)
            participant = None
            if member:
                r, nick, av, level = member
                if manage or life.eligible(r) or (user and user.id == r.user_id):
                    participant = dict(user_id=r.user_id, user_nickname=nick, user_avatar=av,
                                       confirmed=life.eligible(r), user_ntrp_level=float(level) if level is not None else None)
            seats.append(dict(seat=seat_no, occupied=member is not None, participant=participant,
                              gender=("male" if seat_no == 1 else "female") if t.config and life.config(t).discipline == "mixed" else None))
        data["entry_teams"].append(dict(id=team.id, group_no=team.group_no, position=team.position, seats=seats))
    from app.services import tournament_adjustment as adjustment
    permitted = False
    if user:
        try:
            await get_club_admin(t.club_id, user, db)
            permitted = _v(user.role) == "platform_admin" or t.club_id is not None
        except HTTPException:
            pass
    data["can_adjust_draw"] = bool(permitted and d and d.version == t.draw_version and
        t.roster_frozen and _v(t.status) not in ("cancelled", "finished") and not adjustment.played(data["matches"]))
    data["draw_positions"] = adjustment.draw_positions(d.snapshot, data["teams"], data["matches"]) if d else []
    data["draw_block_reason"] = ""
    if manage and t.config and (not d or d.stage == "initial"):
        try:
            entries.ready(t, entry_teams, [r for r, *_ in rows], life.eligible)
        except ValueError as exc:
            data["draw_block_reason"] = str(exc)
    data["my_draw"] = (
        engine.personal_position(data["teams"], data["matches"], user.id, is_gold_silver_draw(d))
        if user
        else None
    )
    active = [
        r for r, *_ in rows if r.admission == "active" and r.approval == "approved"
    ]
    data["registration_groups"] = [
        dict(
            group_no=g,
            capacity=life.group_capacity(t, g),
            reserved=sum(r.requested_group == g for r in active),
        )
        for g in range(1, (life.config(t).group_count if t.config else 1) + 1)
    ]
    if not d and t.config:
        cfg = life.config(t)
        count = (t.max_participants or 16) // (1 if cfg.discipline == "singles" else 2)
        try:
            groups, template = engine.build(list(range(1, count + 1)), cfg, "template")
            data["bracket_preview"] = dict(
                teams=[
                    dict(id=i, name="待抽签", group_no=g)
                    for g, ids in enumerate(groups, 1)
                    for i in ids
                ],
                matches=template,
            )
        except ValueError:
            data["bracket_preview"] = None
    if not t.published_version and t.config:
        try:
            cfg = life.config(t)
            grouped = entries.ready(t, entry_teams, [r for r, *_ in rows], life.eligible)
            preview_teams = [
                dict(id=p["entry_team_id"], group_no=p["group_no"], name=f"队伍{i}", user_ids=p["user_ids"])
                for i, p in enumerate(grouped, 1)
            ]
            preview_groups = [[team["id"] for team in preview_teams if team["group_no"] == group]
                              for group in range(1, cfg.group_count + 1)]
            preview_matches = engine.build_groups(preview_groups, cfg)
            engine.schedule(preview_matches, cfg, t.start_time)
            data["participant_preview"] = dict(
                my_draw=engine.personal_position(preview_teams, preview_matches, user.id, cfg.format == "gold_silver") if user else None,
                teams=preview_teams,
                matches=preview_matches,
                note="临时对阵预览，随报名变化，正式签表以主办方发布为准",
            )
        except ValueError:
            data["participant_preview"] = None
    data["history"] = [
        dict(
            version=x.version,
            stage=x.stage,
            published=bool(x.published_at),
            reason=x.reason,
        )
        for x in (
            await db.execute(
                select(TournamentDraw)
                .where(TournamentDraw.tournament_id == ident)
                .order_by(TournamentDraw.version)
            )
        )
        .scalars()
        .all()
        if manage or x.published_at
    ]
    if data["unchecked_count"]:
        data["draw_block_reason"] = f"还有{data['unchecked_count']}位参赛者未签到"
    return data


@router.get("/{ident}/draws/{version}")
async def get_draw(
    ident: int,
    version: int,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    t = await db.get(Tournament, ident)
    if not t:
        raise HTTPException(404, "赛事不存在")
    d = await draw_for(db, t, version)
    if not d or (not d.published_at and not await is_admin(db, t, user)):
        raise HTTPException(404, "签表未发布")
    ms = await matches_for(db, d)
    ranks = await rankings(db, d, ms)
    utr_status = await utr_scores.statuses(db, ms) if t.utr_certified else {}
    return dict(
        version=d.version,
        stage=d.stage,
        teams=await teams_for(db, d),
        matches=[dict(match_dict(m), utr_sync=utr_status.get(m.id)) for m in ms],
        rankings=ranks,
        overall_rankings=overall_rankings(t, d, ms, ranks),
        overall_champion_id=gold_silver_champion(d, ms),
    )


def checkin_open(t):
    return (life.checkin_required(t) and _v(t.status) in ("open", "ongoing")
            and t.start_time - timedelta(minutes=30) <= life.now())


@router.get("/{ident}/registration-conflicts")
async def registration_conflicts(ident: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    t = await db.get(Tournament, ident)
    if not t:
        raise HTTPException(404, "赛事不存在")
    rows = (await db.execute(select(Tournament).join(TournamentRegistration,
        TournamentRegistration.tournament_id == Tournament.id).where(
        TournamentRegistration.user_id == user.id,
        TournamentRegistration.admission.in_(("active", "review", "waitlisted")),
        TournamentRegistration.status != TournamentRegStatus.cancelled,
        Tournament.id != ident, Tournament.status.notin_(("finished", "cancelled")),
        Tournament.start_time < t.end_time, Tournament.end_time > t.start_time))).scalars().all()
    return [dict(id=x.id, title=x.title, start_time=x.start_time, end_time=x.end_time) for x in rows]


@router.post("/{ident}/registrations/{registration_id}/check-in")
async def check_in(ident: int, registration_id: int, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    t = await life.locked_event(db, ident)
    r = await db.get(TournamentRegistration, registration_id)
    if not r or r.tournament_id != ident:
        raise HTTPException(404, "报名不存在")
    if r.user_id != user.id:
        await admin(db, t, user)
    if not life.checkin_required(t):
        raise HTTPException(409, "本赛事未启用签到")
    if not life.eligible(r) or _v(t.status) not in ("open", "ongoing"):
        raise HTTPException(409, "仅有效已确认报名可以签到")
    if r.checked_in_at:
        return dict(checked_in_at=r.checked_in_at)
    if not checkin_open(t):
        raise HTTPException(409, "签到于计划开赛前30分钟开放")
    r.checked_in_at = life.now()
    r.checked_in_by = user.id
    life.audit(db, t, user, "checked_in", {"registration_id":r.id})
    return dict(checked_in_at=r.checked_in_at)


@router.post("/{ident}/register")
async def register_tournament(
    ident: int,
    req: RegistrationCommand = RegistrationCommand(),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await life.refresh_admissions(db, t)
    if t.registration_closed or _v(t.status) != "open":
        raise HTTPException(409, "报名已关闭")
    if life.online_fee(t) and not get_settings().WX_PAY_ENABLED:
        raise HTTPException(503, "赛事线上支付尚未开放")
    cfg = life.config(t) if t.config else None
    if cfg and cfg.discipline == "mixed" and not req.gender:
        raise HTTPException(422, "混双报名需要填写性别")
    r = (
        await db.execute(
            select(TournamentRegistration).where(
                TournamentRegistration.tournament_id == ident,
                TournamentRegistration.user_id == user.id,
            ).with_for_update().execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if r and r.admission not in ("cancelled", "expired", "rejected"):
        raise HTTPException(409, "已经报名")
    player_id = await utr_scores.registration_player_id(db, user.id) if t.utr_certified else None
    if not r:
        r = TournamentRegistration(tournament_id=ident, user_id=user.id)
        db.add(r)
    life.group_capacity(t, req.requested_group)
    r.utr_player_id = player_id
    r.utr_authorized_at = life.now() if player_id and req.utr_consent else None
    r.requested_group = req.requested_group
    r.gender = req.gender
    r.partner_user_id = None
    r.invite_token = None
    r.order_id = None
    r.approval = "pending" if cfg and cfg.approval_required else "approved"
    r.payment = "none"
    r.admission = "review"
    r.status = TournamentRegStatus.registered
    r.created_at = life.now()
    r.checked_in_at = None
    r.checked_in_by = None
    r.review_reason = None
    await db.flush()
    if cfg and cfg.pairing == "fixed":
        if req.entry_team_id is None or req.entry_seat is None:
            raise HTTPException(422, "请先选择队伍空位")
        await entries.claim(db, t, r, req.entry_team_id, req.entry_seat)
    elif req.entry_team_id is not None or req.entry_seat is not None:
        raise HTTPException(422, "本比赛不支持自选搭档席位")
    if r.approval == "approved":
        await life.admit(db, t, r)
    life.audit(db, t, user, "registered", {"registration_id": r.id})
    return dict(
        msg="ok",
        registration_id=r.id,
        admission=r.admission,
        payment=r.payment,
        order={"id": r.order_id} if r.order_id else None,
    )


@router.post("/{ident}/registrations/{reg_id}/review")
async def review(
    ident: int,
    reg_id: int,
    req: ReviewCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    if t.user_id != user.id:
        raise HTTPException(403, "只有比赛发起者可以审核报名")
    await life.refresh_admissions(db, t)
    if t.roster_frozen:
        raise HTTPException(409, "名单已冻结")
    r = await db.get(TournamentRegistration, reg_id)
    if (not r or r.tournament_id != ident or r.approval != "pending"
        or r.admission != "review" or _v(r.status) != "registered"
        or _v(t.status) != "open"):
        raise HTTPException(409, "没有待审核报名")
    r.review_reason = req.reason
    r.approval = "approved" if req.approved else "rejected"
    if req.approved:
        await life.admit(db, t, r)
    else:
        r.admission = "rejected"
        r.status = TournamentRegStatus.cancelled
        await entries.release(db, t, r)
    life.audit(
        db,
        t,
        user,
        "reviewed",
        {"registration_id": r.id, "approved": req.approved, "reason": req.reason},
    )
    db.add(Notification(user_id=r.user_id, type=NotificationType.tournament,
        title="比赛报名已通过" if req.approved else "比赛报名未通过",
        content=f"《{t.title}》" + ("报名已通过。" if req.approved else f"报名未通过：{req.reason}"),
        ref_id=t.id, ref_type="tournament"))
    return {"msg": "ok"}


@router.post("/{ident}/registrations/{reg_id}/cancel")
async def cancel_registration(
    ident: int,
    reg_id: int,
    req: ReasonCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    r = await db.get(TournamentRegistration, reg_id)
    if not r or r.tournament_id != ident:
        raise HTTPException(404, "报名不存在")
    manage = await is_admin(db, t, user)
    if r.user_id != user.id and not manage:
        raise HTTPException(403, "不能取消他人报名")
    if r.admission in ("cancelled", "expired", "rejected"):
        return {"msg": "ok"}
    if not manage and (
        t.roster_frozen
        or life.now() >= life.cancellation_deadline(t)
    ):
        raise HTTPException(409, "已超过自助取消截止时间，请联系管理员")
    if t.draw_version:
        raise HTTPException(409, "已有签表，请使用管理员退款或取消整个赛事")
    try:
        await life.cancel_registration(db, t, r, req.reason, user)
    except HTTPException as exc:
        # Keep the failed refund record and the organizer notification on record.
        if exc.status_code == 502:
            await db.commit()
        raise
    return {"msg": "ok"}


@router.post("/{ident}/registrations/{reg_id}/refund")
async def refund_registration(
    ident: int,
    reg_id: int,
    req: ReasonCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await admin(db, t, user)
    r = await db.get(TournamentRegistration, reg_id)
    if not r or r.tournament_id != ident or not r.order_id:
        raise HTTPException(404, "无报名订单")
    o = await life.locked_order(db, r.order_id)
    if _v(o.status) not in ("paid", "refunding", "refunded"):
        raise HTTPException(409, "订单未真实支付")
    # Already refunded orders only need the seat released, never a second refund.
    try:
        await life.cancel_registration(db, t, r, req.reason, user)
    except HTTPException as exc:
        if exc.status_code == 502:
            await db.commit()
        raise
    life.audit(
        db, t, user, "admin_refund", {"registration_id": reg_id, "reason": req.reason}
    )
    return {"msg": "ok"}


@router.post("/{ident}/registrations/{reg_id}/verify-payment")
async def verify_legacy(
    ident: int,
    reg_id: int,
    req: ReasonCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await admin(db, t, user)
    r = await db.get(TournamentRegistration, reg_id)
    if (
        not r
        or r.tournament_id != ident
        or r.payment != "unverified"
        or t.roster_frozen
    ):
        raise HTTPException(409, "没有待核验的历史报名，或名单已冻结")
    r.payment = "verified"
    r.status = TournamentRegStatus.confirmed
    await life.refresh_admissions(db, t)
    life.audit(
        db,
        t,
        user,
        "legacy_registration_verified",
        {"registration_id": r.id, "reason": req.reason},
    )
    return {"msg": "ok", "note": "仅核验参赛资格，未伪造微信收款或退款依据"}


@router.post("/{ident}/group")
async def select_group(
    ident: int,
    req: RegistrationCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    rows = await life.refresh_admissions(db, t)
    if t.roster_frozen or _v(t.status) != "open":
        raise HTTPException(409, "名单已冻结，不能更改分组")
    r = await own(db, t, user)
    if r.admission not in ("active", "review", "waitlisted"):
        raise HTTPException(409, "当前报名不能选组")
    if life.config(t).pairing == "fixed":
        raise HTTPException(409, "固定搭档比赛请通过队伍空位选组")
    life.group_capacity(t, req.requested_group)
    if r.partner_user_id and r.requested_group != req.requested_group:
        raise HTTPException(409, "已组队后不能单独换组，请先取消报名后重新组队")
    r.requested_group = req.requested_group
    if r.admission == "active" and not life.group_available(
        t, r, [p for p in rows if p.admission == "active" and p.approval == "approved"]
    ):
        raise HTTPException(409, "该组名额已满或混双性别名额已满")
    if r.entry_team_id:
        await entries.claim(db, t, r)
    life.audit(
        db,
        t,
        user,
        "group_selected",
        {"registration_id": r.id, "group_no": req.requested_group},
    )
    return {"msg": "ok"}


@router.post("/{ident}/team-seat")
async def select_team_seat(ident: int, req: RegistrationCommand,
                          user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    t = await life.locked_event(db, ident)
    await life.refresh_admissions(db, t)
    if t.roster_frozen or t.registration_closed or _v(t.status) != "open":
        raise HTTPException(409, "名单已冻结或报名已关闭")
    if life.config(t).pairing != "fixed":
        raise HTTPException(409, "仅固定搭档比赛可自选队伍")
    r = await own(db, t, user)
    if r.admission not in ("active", "review"):
        raise HTTPException(409, "当前报名不能选择队伍")
    if req.entry_team_id is None or req.entry_seat is None:
        raise HTTPException(422, "请选择队伍空位")
    await entries.claim(db, t, r, req.entry_team_id, req.entry_seat)
    life.audit(db, t, user, "team_seat_selected", {"registration_id": r.id, "entry_team_id": r.entry_team_id, "seat": r.entry_seat})
    return {"msg": "ok"}


@router.get("/{ident}/invitations/{token}")
async def invitation_seat(ident: int, token: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    t = await db.get(Tournament, ident)
    if not t or t.roster_frozen or t.registration_closed or life.now() >= (t.registration_deadline or t.start_time) or _v(t.status) != "open":
        raise HTTPException(409, "报名已关闭")
    sender = await db.scalar(select(TournamentRegistration).where(
        TournamentRegistration.tournament_id == ident, TournamentRegistration.invite_token == token))
    if not sender or not sender.entry_team_id or sender.partner_user_id or life.config(t).pairing != "fixed":
        raise HTTPException(409, "搭档邀请已失效")
    return dict(entry_team_id=sender.entry_team_id, entry_seat=3-sender.entry_seat)


@router.post("/{ident}/invitations/{token}/accept")
async def accept_invitation(
    ident: int,
    token: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await life.refresh_admissions(db, t)
    if t.roster_frozen or t.registration_closed or _v(t.status) != "open":
        raise HTTPException(409, "名单已冻结")
    sender = (
        await db.execute(
            select(TournamentRegistration).where(
                TournamentRegistration.tournament_id == ident,
                TournamentRegistration.invite_token == token,
            )
        )
    ).scalar_one_or_none()
    receiver = await own(db, t, user)
    if (
        not sender
        or sender.user_id == user.id
        or sender.partner_user_id
        or receiver.partner_user_id
        or sender.admission not in ("active", "waitlisted", "review")
        or receiver.admission not in ("active", "waitlisted", "review")
    ):
        raise HTTPException(409, "搭档邀请失效或已组队")
    if life.config(t).discipline == "mixed" and {sender.gender, receiver.gender} != {
        "male",
        "female",
    }:
        raise HTTPException(422, "混双搭档必须一男一女")
    if life.config(t).pairing != "fixed" or not sender.entry_team_id:
        raise HTTPException(409, "本比赛不支持固定搭档邀请")
    await entries.claim(db, t, receiver, sender.entry_team_id, 3 - sender.entry_seat)
    life.audit(db, t, user, "partner_confirmed", {"users": [sender.user_id, user.id]})
    return {"msg": "ok"}


@router.post("/{ident}/pay")
async def pay_tournament(
    ident: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await check_rate_limit(
        f"rate:pay:{user.id}",
        max_requests=get_settings().RATE_LIMIT_PAY_PER_MINUTE,
        window_seconds=60,
    )
    t = await life.locked_event(db, ident)
    return await life.pay(db, t, await own(db, t, user), user)


@router.post("/{ident}/payment-status")
async def payment_status(
    ident: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    r = await own(db, t, user)
    if r.order_id and r.payment == "pending":
        o = await life.locked_order(db, r.order_id)
        data = await life.wx_call("query", out_trade_no=o.order_no)
        if data.get("trade_state") == "SUCCESS":
            await life.payment_success(db, data)
    await life.refresh_admissions(db, t)
    return dict(payment=r.payment, admission=r.admission, status=_v(r.status))


@router.post("/{ident}/close-registration")
async def close_registration(
    ident: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await admin(db, t, user)
    t.registration_closed = True
    t.roster_frozen = True
    life.audit(db, t, user, "roster_frozen", {})
    return {"msg": "ok"}


@router.post("/{ident}/reopen-registration")
async def reopen_registration(ident: int, user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)):
    t = await life.locked_event(db, ident)
    await admin(db, t, user)
    if t.draw_version or _v(t.status) != "open":
        raise HTTPException(409, "已有签表或赛事状态不允许重新开放报名")
    current = life.now()
    if current >= t.end_time:
        raise HTTPException(409, "赛事已到结束时间，不能重新开放报名")
    if current >= (t.registration_deadline or t.start_time):
        t.registration_deadline = t.end_time
    t.registration_closed = False
    t.roster_frozen = False
    life.audit(db, t, user, "registration_reopened", {
        "registration_deadline": (t.registration_deadline or t.start_time).isoformat(),
    })
    return {"msg": "ok"}


async def persist_matches(db, d, rows):
    ids = {}
    for row in rows:
        data = {
            k: v for k, v in row.items() if k not in ("key", "source_a", "source_b")
        }
        data["source_a_id"] = ids.get(row.get("source_a"))
        data["source_b_id"] = ids.get(row.get("source_b"))
        m = TournamentMatch(draw_id=d.id, **data)
        db.add(m)
        await db.flush()
        ids[row["key"]] = m.id


@router.post("/{ident}/draw")
async def create_draw(
    ident: int,
    req: DrawCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await admin(db, t, user)
    regs = await life.refresh_admissions(db, t)
    cfg = life.config(t)
    prior = (
        await db.execute(
            select(TournamentDraw).where(
                TournamentDraw.tournament_id == ident,
                TournamentDraw.idempotency_key == req.idempotency_key,
            )
        )
    ).scalar_one_or_none()
    if prior:
        return {"version": prior.version}
    if _v(t.status) in ("cancelled", "finished"):
        raise HTTPException(409, "赛事已结束或取消")
    if not t.draw_version and life.now() < life.cancellation_deadline(t):
        raise HTTPException(409, "自助取消及退款截止后才能抽签")
    freeze_on_draw = req.stage == "initial" and not t.draw_version and life.can_draw_early(t, regs)
    if not t.roster_frozen and not freeze_on_draw:
        raise HTTPException(409, "请先关闭报名并冻结名单")
    if req.expected_version != t.draw_version:
        raise HTTPException(409, "签表版本已变化，请刷新")
    old = await draw_for(db, t)
    old_matches = await matches_for(db, old)
    superseded_version = old.version if old else None
    played = any(m.status == "completed" for m in old_matches)
    if t.utr_certified and old and old.stage == req.stage and await utr_scores.statuses(db, old_matches):
        raise HTTPException(409, "已有 UTR 报分记录，请先核对赛果，不能重抽当前阶段")
    if old and old.stage == "knockout" and req.stage == "initial":
        raise HTTPException(409, "不能回退已完成的小组赛，请重抽当前淘汰阶段")
    if (
        old
        and req.stage == "initial"
        and (not req.reason.strip() or (played and not req.archive_results))
    ):
        raise HTTPException(409, "重抽须填写原因；已有结果时须明确确认归档旧结果")
    if life.checkin_required(t) and any(life.eligible(r) and not r.checked_in_at for r in regs):
        raise HTTPException(409, "请先完成全部参赛者签到，再抽签")
    seed = secrets.token_hex(16)
    snapshot = {}
    origins = {}
    if req.stage == "knockout":
        if cfg.format != "groups_knockout" or not old:
            raise HTTPException(409, "当前不能生成淘汰阶段")
        if old.stage == "knockout":
            if not req.reason.strip() or (played and not req.archive_results):
                raise HTTPException(
                    409, "重抽须填写原因；已有结果时须明确确认归档旧结果"
                )
            old = await draw_for(db, t, old.snapshot["source_version"])
            old_matches = await matches_for(db, old)
        if not old.published_at:
            raise HTTPException(409, "请先发布小组赛签表")
        if any(m.status != "completed" for m in old_matches):
            raise HTTPException(409, "小组赛尚未全部完成")
        ranks = await rankings(db, old, old_matches)
        oldteams = await teams_for(db, old)
        chosen = []
        for group in range(1, cfg.group_count + 1):
            group_rows = [r for r in ranks if r["group_no"] == group]
            if len(group_rows) < cfg.qualifiers_per_group or any(
                r["tie_unresolved"] for r in group_rows
            ):
                raise HTTPException(409, "请先处理同分排名或调整晋级人数")
            chosen += [r["team_id"] for r in group_rows[: cfg.qualifiers_per_group]]
        players = [next(x for x in oldteams if x["id"] == i) for i in chosen]
        snapshot = {
            "source_version": old.version,
            "qualifiers": chosen,
            "roster": old.snapshot.get("roster", []),
        }
    else:
        roster = [
            row_dict(r, "user_id gender partner_user_id requested_group")
            for r in regs
            if life.eligible(r)
        ]
        try:
            players = entries.ready(t, await entries.teams(db, t), regs, life.eligible)
        except ValueError as exc:
            raise HTTPException(409, str(exc))
        snapshot = {"roster": roster}
    d = TournamentDraw(
        tournament_id=ident,
        version=t.draw_version + 1,
        stage=req.stage,
        idempotency_key=req.idempotency_key,
        seed=seed,
        snapshot=dict(snapshot, config=cfg.model_dump()),
        created_by=user.id,
        reason=req.reason,
    )
    db.add(d)
    await db.flush()
    team_ids = []
    for i, p in enumerate(players, 1):
        team = TournamentTeam(
            draw_id=d.id, group_no=1, name=f"队伍{i}", origin_group=p.get("group_no")
        )
        db.add(team)
        await db.flush()
        team_ids.append(team.id)
        origins[team.id] = p.get("group_no")
        for uid in p["user_ids"]:
            db.add(TournamentTeamMember(draw_id=d.id, team_id=team.id, user_id=uid))
    try:
        if req.stage == "knockout":
            groups = [team_ids]
            rows = engine.qualified_draw(team_ids, origins, seed, cfg.third_place)
        else:
            groups = [
                [i for i, p in zip(team_ids, players) if p["group_no"] == g]
                for g in range(1, cfg.group_count + 1)
            ]
            for g, ids in enumerate(groups, 1):
                random.Random(seed + str(g)).shuffle(ids)
            rows = engine.build_groups(groups, cfg)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    for g, ids in enumerate(groups, 1):
        for i in ids:
            (await db.get(TournamentTeam, i)).group_no = g
    start = (
        max(
            t.start_time,
            max(
                (m.scheduled_end for m in old_matches if m.scheduled_end),
                default=t.start_time,
            ),
        )
        if req.stage == "knockout"
        else t.start_time
    )
    start = max(start, life.now())
    engine.schedule(rows, cfg, start)
    overflow = any(m.get("scheduled_end", start) > t.end_time for m in rows)
    if overflow:
        for m in rows:
            for key in ("court", "scheduled_at", "scheduled_end"):
                m.pop(key, None)
    from app.services import tournament_adjustment as adjustment
    d.snapshot = dict(d.snapshot, positions=adjustment.initial_positions(groups, rows))
    await persist_matches(db, d, rows)
    if freeze_on_draw:
        t.registration_closed = True
        t.roster_frozen = True
        life.audit(db, t, user, "roster_frozen", {"source": "full_draw"})
    t.draw_version = d.version
    if req.publish:
        d.published_at = life.now()
        t.published_version = d.version
        life.audit(db, t, user, "draw_published", {"version": d.version})
    if old and played and req.archive_results:
        life.audit(
            db,
            t,
            user,
            "results_archived",
            {
                "old_version": superseded_version,
                "new_version": d.version,
                "reason": req.reason,
            },
        )
    life.audit(
        db,
        t,
        user,
        "draw_created",
        {"version": d.version, "reason": req.reason, "stage": req.stage},
    )
    return dict(
        version=d.version,
        overflows=overflow,
        note="预计赛程超出赛事时间，请手动排场" if overflow else "",
    )


@router.post("/{ident}/draw/publish")
async def publish_draw(
    ident: int,
    req: VersionCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await admin(db, t, user)
    d = await draw_for(db, t)
    if (
        not d
        or req.expected_version != d.version
        or _v(t.status) in ("cancelled", "finished")
    ):
        raise HTTPException(409, "签表版本已变化或赛事已结束")
    if not d.published_at:
        d.published_at = life.now()
        t.published_version = d.version
    life.audit(db, t, user, "draw_published", {"version": d.version})
    return {"msg": "ok"}


async def editable(db, t, req, user):
    await admin(db, t, user)
    d = await draw_for(db, t)
    if (
        not d
        or d.version != req.expected_version
        or _v(t.status) in ("cancelled", "finished")
    ):
        raise HTTPException(409, "签表版本变化或赛事已结束")
    return d, await matches_for(db, d)


async def update_resolved(db, matches):
    rows = [match_dict(m) for m in matches]
    engine.resolve(rows)
    for m, data in zip(matches, rows):
        for k in ("team_a_id", "team_b_id", "winner_id", "status"):
            setattr(m, k, data.get(k))


@router.put("/{ident}/matches/{match_id}/result")
async def record_result(
    ident: int,
    match_id: int,
    req: ResultCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    d, ms = await editable(db, t, req, user)
    if not d.published_at:
        raise HTTPException(409, "请先发布签表")
    m = next((m for m in ms if m.id == match_id), None)
    if not m or not m.team_a_id or not m.team_b_id or m.status == "bye":
        raise HTTPException(409, "对阵双方尚未确定")
    downstream = {m.id}
    for other in ms:
        if other.source_a_id in downstream or other.source_b_id in downstream:
            downstream.add(other.id)
            if other.status == "completed":
                raise HTTPException(409, "请先撤销下游比赛结果")
    if m.status == "completed" and not req.reason.strip():
        raise HTTPException(422, "修改结果必须填写原因")
    cfg = life.config(t)
    if req.is_draw:
        if (
            m.kind != "round_robin"
            or not cfg.allow_draw
            or req.winner_id
            or req.walkover
        ):
            raise HTTPException(422, "此比赛不能录入平局")
    elif req.winner_id not in (m.team_a_id, m.team_b_id):
        raise HTTPException(422, "请选择对阵中的胜者")
    score = req.score.strip()
    if not req.walkover and not re.fullmatch(r"[0-9]{1,3}:[0-9]{1,3}( [0-9]{1,3}:[0-9]{1,3})*", score):
        raise HTTPException(422, "请填写双方数字比分，如 6:4 6:3")
    utr_sync = await utr_scores.prepare_score(db, t, d, m, req, score) if t.utr_certified else None
    m.winner_id = req.winner_id
    m.score = "" if req.walkover else score
    m.is_draw = req.is_draw
    m.walkover = req.walkover
    m.status = "completed"
    d.tie_orders = None
    await update_resolved(db, ms)
    t.status = TournamentStatus.ongoing
    life.audit(
        db,
        t,
        user,
        "result_recorded",
        {
            "match_id": m.id,
            "winner_id": req.winner_id,
            "score": m.score,
            "reason": req.reason,
        },
    )
    return {"msg": "ok", "utr_sync": utr_sync} if utr_sync else {"msg": "ok"}


@router.post("/{ident}/matches/{match_id}/utr-submit")
async def submit_utr_result(
    ident: int,
    match_id: int,
    req: UtrSubmitCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await admin(db, t, user)
    d = await draw_for(db, t)
    if not t.utr_certified or _v(t.status) == "cancelled" or not d or not d.published_at or d.version != req.expected_version:
        raise HTTPException(409, "赛事或签表状态已变化，请刷新后重试")
    m = await db.get(TournamentMatch, match_id)
    if not m or m.draw_id != d.id or m.status != "completed" or m.is_draw or m.walkover:
        raise HTTPException(409, "此场次没有可提交 UTR 的比分")
    status = await utr_scores.submit_draft(db, t, m, req.draft_token)
    return {"utr_sync": status}


@router.post("/{ident}/matches/{match_id}/utr-retry")
async def retry_utr_result(
    ident: int,
    match_id: int,
    _user: User = Depends(get_platform_admin),
    db: AsyncSession = Depends(get_db),
    receipt_id: Annotated[int | None, Query(ge=1, le=2**64-1)] = None,
):
    match = await db.scalar(select(TournamentMatch.id)
        .join(TournamentDraw, TournamentMatch.draw_id == TournamentDraw.id)
        .where(TournamentDraw.tournament_id == ident, TournamentMatch.id == match_id,
               TournamentMatch.status == "completed"))
    if match is None:
        raise HTTPException(404, "未找到已录分场次")
    return {"utr_sync": await utr_scores.retry_score(db, match_id, receipt_id)}


@router.post("/{ident}/matches/{match_id}/reset")
async def reset_result(
    ident: int,
    match_id: int,
    req: ResultCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    d, ms = await editable(db, t, req, user)
    if not req.reason.strip():
        raise HTTPException(422, "撤销结果须填写原因")
    m = next((m for m in ms if m.id == match_id), None)
    if not m or m.status != "completed":
        raise HTTPException(409, "无可撤销结果")
    descendants = {m.id}
    for other in ms:
        if other.source_a_id in descendants or other.source_b_id in descendants:
            descendants.add(other.id)
            if other.status == "completed":
                raise HTTPException(409, "请先撤销下游比赛结果")
    if t.utr_certified:
        job = await utr_scores.score_edit_guard(db, m.id)
        if job:
            await db.delete(job)
    m.status = "pending"
    m.winner_id = None
    m.score = None
    m.is_draw = False
    m.walkover = False
    d.tie_orders = None
    await update_resolved(db, ms)
    life.audit(db, t, user, "result_reset", {"match_id": m.id, "reason": req.reason})
    return {"msg": "ok"}


@router.put("/{ident}/matches/{match_id}/schedule")
async def schedule_match(
    ident: int,
    match_id: int,
    req: ScheduleCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    d, ms = await editable(db, t, req, user)
    cfg = life.config(t)
    m = next((m for m in ms if m.id == match_id), None)
    if not m or m.status != "pending" or m.kind == "advance":
        raise HTTPException(422, "只有待进行的场次可以排场")
    if req.court not in cfg.courts:
        raise HTTPException(422, "请选择本赛事配置中的场地")
    if not t.start_time <= req.start_time < t.end_time:
        raise HTTPException(422, "开始时间须在赛事时间范围内")
    planned_end = req.start_time + timedelta(minutes=cfg.match_minutes)
    end = min(planned_end, t.end_time)
    ancestors = {}

    def potential(x):
        if x.id in ancestors:
            return ancestors[x.id]
        ids = set()
        for team, source in ((x.team_a_id, x.source_a_id), (x.team_b_id, x.source_b_id)):
            if team:
                ids.add(team)
                continue
            parent = next((a for a in ms if a.id == source), None)
            if parent:
                ids |= potential(parent)
        ancestors[x.id] = ids
        return ids

    for parent_id in (m.source_a_id, m.source_b_id):
        parent = next((x for x in ms if x.id == parent_id), None)
        if (
            parent
            and parent.status == "pending"
            and (not parent.scheduled_at or parent.scheduled_at >= req.start_time)
        ):
            raise HTTPException(409, "请先安排前置比赛，并将本场开始时间排在其后")
    shortened = {}
    for other in ms:
        if other.id == m.id or not other.scheduled_at or other.status != "pending":
            continue
        follows = m.id in (other.source_a_id, other.source_b_id)
        if follows and other.scheduled_at <= req.start_time:
            raise HTTPException(409, "本场开始时间须早于后续场次")
        shares_resources = (follows or other.id in (m.source_a_id, m.source_b_id)
                            or other.court == req.court or bool(potential(m) & potential(other)))
        if not shares_resources:
            continue
        if other.scheduled_at == req.start_time:
            raise HTTPException(409, "同一时间已有使用该场地或参赛者的场次")
        if other.scheduled_at > req.start_time:
            end = min(end, other.scheduled_at)
        elif other.scheduled_end and other.scheduled_end > req.start_time:
            shortened[other.id] = other
    limit = min(len(cfg.courts), cfg.max_parallel or len(cfg.courts))
    overlapping = [other for other in ms if other.id != m.id and other.id not in shortened
                   and other.status == "pending" and other.scheduled_at and other.scheduled_end
                   and other.scheduled_at < end and other.scheduled_end > req.start_time]
    simultaneous = [other for other in overlapping if other.scheduled_at == req.start_time]
    if len(simultaneous) >= limit:
        raise HTTPException(409, "同一开始时间的场次数已达上限")
    earlier = sorted((other for other in overlapping if other.scheduled_at < req.start_time),
                     key=lambda other: (other.scheduled_end, other.id))
    excess = len(earlier) + len(simultaneous) + 1 - limit
    for other in earlier[:max(0, excess)]:
        shortened[other.id] = other
    intervals = [(req.start_time, 1), (end, -1)]
    for other in overlapping:
        if other.id in shortened:
            continue
        intervals += [
            (max(req.start_time, other.scheduled_at), 1),
            (min(end, other.scheduled_end), -1),
        ]
    concurrent = 0
    for at, change in sorted(intervals):
        concurrent += change
        if concurrent > limit:
            end = at
            break
    m.court = req.court
    m.scheduled_at = req.start_time
    m.scheduled_end = end
    for other in shortened.values():
        other.scheduled_end = req.start_time
    life.audit(
        db,
        t,
        user,
        "match_scheduled",
        {"match_id": m.id, "court": req.court, "time": req.start_time.isoformat(),
         "shortened_match_ids": sorted(shortened.keys() | ({m.id} if end < planned_end else set()))},
    )
    return {"msg": "ok", "duration_adjusted": end < planned_end or bool(shortened)}


@router.post("/{ident}/tie-order")
async def tie_order(
    ident: int,
    req: TieCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    d, ms = await editable(db, t, req, user)
    ids = [x["id"] for x in await teams_for(db, d) if x["group_no"] == req.group_no]
    if (
        set(ids) != set(req.team_ids)
        or len(ids) != len(req.team_ids)
        or any(m.status != "completed" for m in ms if m.group_no == req.group_no)
    ):
        raise HTTPException(422, "请提交该组完整队伍顺序，且先完成小组赛")
    d.tie_orders = dict(d.tie_orders or {}, **{str(req.group_no): req.team_ids})
    life.audit(
        db,
        t,
        user,
        "tie_resolved",
        {"group_no": req.group_no, "team_ids": req.team_ids, "reason": req.reason},
    )
    return {"msg": "ok"}


@router.post("/{ident}/finish")
async def finish(
    ident: int,
    req: VersionCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    d, ms = await editable(db, t, req, user)
    if (
        not d.published_at
        or not ms
        or any(m.status not in ("completed", "bye") for m in ms)
    ):
        raise HTTPException(409, "尚有比赛未完成")
    if life.config(t).format == "groups_knockout" and d.stage != "knockout":
        raise HTTPException(409, "请先完成淘汰阶段")
    if any(r["tie_unresolved"] for r in await rankings(db, d, ms)):
        raise HTTPException(409, "请先处理同分排名")
    t.status = TournamentStatus.finished
    life.audit(db, t, user, "finished", {})
    return {"msg": "ok"}


@router.post("/{ident}/cancel")
async def cancel_event(
    ident: int,
    req: ReasonCommand,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await life.locked_event(db, ident)
    await admin(db, t, user)
    if _v(t.status) == "finished":
        raise HTTPException(409, "已结束的比赛不能取消")
    if _v(t.status) == "cancelled":
        return {"msg": "ok"}
    t.status = TournamentStatus.cancelled
    t.registration_closed = True
    t.roster_frozen = True
    refund_failed = 0
    for r in await life.registrations(db, t):
        try:
            await life.cancel_registration(db, t, r, req.reason, user)
        except HTTPException as exc:
            # One rejected refund must not abort the whole event cancellation.
            if exc.status_code != 502:
                raise
            refund_failed += 1
            await db.commit()
    life.audit(db, t, user, "cancelled", {"reason": req.reason})
    return {"msg": "ok", "refund_failed": refund_failed}


@router.get("/{ident}/audit")
async def audit_log(
    ident: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    t = await db.get(Tournament, ident)
    if not t:
        raise HTTPException(404, "赛事不存在")
    await admin(db, t, user)
    return [
        row_dict(x, "id actor_id action detail created_at")
        for x in (
            await db.execute(
                select(TournamentAudit)
                .where(TournamentAudit.tournament_id == ident)
                .order_by(TournamentAudit.id.desc())
                .limit(200)
            )
        )
        .scalars()
        .all()
    ]


@router.post("/{ident}/draw/adjust")
async def adjust_draw(ident: int, req: DrawAdjustCommand,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    from app.services import tournament_adjustment as adjustment
    t = await life.locked_event(db, ident)
    # Deliberately do not use admin(): ordinary creator ownership is insufficient.
    await get_club_admin(t.club_id, user, db)
    if t.club_id is None and _v(user.role) != "platform_admin":
        raise HTTPException(403, "无主办俱乐部的赛事仅平台管理员可调整签表")
    prior = await db.scalar(select(TournamentDraw).where(TournamentDraw.tournament_id == ident,
        TournamentDraw.idempotency_key == req.idempotency_key))
    if prior:
        if prior.snapshot.get("adjustment_request") != req.model_dump():
            raise HTTPException(409, "幂等键已用于其他调整")
        return dict(version=prior.version)
    d = await draw_for(db, t)
    if not d or req.expected_version != t.draw_version or not t.roster_frozen or _v(t.status) in ("cancelled", "finished"):
        raise HTTPException(409, "签表版本已变化或赛事不能调整，请刷新")
    rows = [match_dict(m) for m in await matches_for(db, d)]
    if adjustment.played(rows):
        raise HTTPException(409, "当前阶段已有比赛结果，不能调整对位")
    teams = await teams_for(db, d)
    knockout = any(m["kind"] == "knockout" for m in rows)
    try:
        positions = adjustment.validate_positions(adjustment.draw_positions(d.snapshot, teams, rows),
            [p.model_dump() for p in req.positions], knockout)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    snapshot = dict(d.snapshot or {}, adjustment_request=req.model_dump(), adjusted_from=d.version)
    new = TournamentDraw(tournament_id=ident, version=t.draw_version+1, stage=d.stage,
        idempotency_key=req.idempotency_key, seed=d.seed, snapshot=snapshot, created_by=user.id, reason=req.reason)
    db.add(new)
    await db.flush()
    mapping = {}
    groups = {s["team_id"]:s["group_no"] for s in positions if s["team_id"] is not None}
    for team in teams:
        clone = TournamentTeam(draw_id=new.id,group_no=groups[team["id"]],name=team["name"],origin_group=team.get("origin_group"))
        db.add(clone)
        await db.flush()
        mapping[team["id"]]=clone.id
        for uid in team["user_ids"]:
            db.add(TournamentTeamMember(draw_id=new.id,team_id=clone.id,user_id=uid))
    new.snapshot = dict(snapshot, positions=[dict(s, team_id=mapping.get(s["team_id"])) for s in positions])
    cfg=life.config(t)
    if cfg.format == "gold_silver":
        seats = [mapping.get(seat["team_id"]) for seat in positions]
        rebuilt = engine.gold_silver_draw(zip(seats[::2], seats[1::2]), cfg)
    else:
        rebuilt = adjustment.rebuild(rows, positions, mapping, knockout)
    # Keep the current stage's starting point, including completed prior stages.
    start=max(t.start_time, life.now(), min((m["scheduled_at"] for m in rows if m.get("scheduled_at")),default=t.start_time))
    if d.stage == "knockout" and snapshot.get("source_version"):
        source=await draw_for(db,t,snapshot["source_version"])
        previous=await matches_for(db,source)
        start=max(start,max((m.scheduled_end for m in previous if m.scheduled_end),default=start))
    engine.schedule(rebuilt,cfg,start)
    overflow=any(m.get("scheduled_end",start)>t.end_time for m in rebuilt)
    if overflow:
        for m in rebuilt:
            for k in ("court","scheduled_at","scheduled_end"): m.pop(k,None)
    await persist_matches(db,new,rebuilt)
    t.draw_version=new.version
    life.audit(db,t,user,"draw_adjusted",dict(old_version=d.version,new_version=new.version,reason=req.reason))
    return dict(version=new.version,overflows=overflow)
