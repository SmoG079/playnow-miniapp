from datetime import datetime
import re
from zoneinfo import ZoneInfo
from typing import Literal
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, update, literal, String, union_all, cast, or_, case, and_
from app.core.config import get_settings
from app.core.database import get_db
from app.core.rate_limit import check_rate_limit
from app.api.deps import get_current_user, _v
from app.models.models import (
    User, UserUtrRecord, UtrConnection, ClubMember, Notification, BookingOrder, Venue, Club,
    VenueTimeSlot, OrderStatus, MatchPost, MatchRegistration, Tournament, TournamentRegistration,
    TournamentDraw, TournamentMatch, TournamentTeam, TournamentTeamMember, UtrScoreJob,
)
from app.schemas.schemas import (
    UserMeResponse, UserUpdate, PaginatedResponse, NotificationBrief,
    BookingDetail, PostBrief, MyPostRegistration, RatingAssessmentRequest, RatingAssessmentResponse,
    UserUtrRecordResponse, UtrMatchHistoryResponse,
)

from app.services import utr_accounts, utr_alerts
from app.services.utr_records import import_utr_snapshot

router = APIRouter(prefix="/users", tags=["users"])


async def get_utr_record_user(
    current_user: User = Depends(get_current_user),
    mini_program_env: str = Query(""),
) -> User:
    # The client environment is a rollout signal. The authenticated user ID scopes all data access.
    if _v(current_user.role) == "platform_admin" or (mini_program_env == "trial" and get_settings().UTR_ENABLED):
        return current_user
    raise HTTPException(403, "当前版本仅系统管理员可查看 UTR 战绩")


@router.get("/me/utr-record", response_model=UserUtrRecordResponse)
async def my_utr_record(current_user: User = Depends(get_utr_record_user), db: AsyncSession = Depends(get_db)):
    """Read stored official UTR values; never derive results or rank locally."""
    stats = await db.get(UserUtrRecord, current_user.id)
    return UserUtrRecordResponse(
        nickname=current_user.nickname, avatar_url=current_user.avatar_url,
        ntrp_level=current_user.ntrp_level, rating=current_user.utr_rating,
        rating_range=stats.rating_range if stats else None,
        utr_synced_at=stats.utr_synced_at if stats else None,
        **{key: getattr(stats, key, None) for key in ("matches_played", "wins", "losses", "world_rank", "age_group")},
    )


@router.post("/me/utr-record/refresh", response_model=UserUtrRecordResponse)
async def refresh_my_utr_record(current_user: User = Depends(get_utr_record_user), db: AsyncSession = Depends(get_db)):
    await utr_accounts.lock_user(db, current_user.id)
    connection = await db.get(UtrConnection, current_user.id, with_for_update=True)
    try:
        utr_accounts.enabled()
        await check_rate_limit(f"utr:record:{current_user.id}", 3, 60)
        already_renewed = not utr_accounts.ready(connection)
        if already_renewed and not await utr_accounts.renew_connection(connection):
            raise HTTPException(409, "UTR 会话已过期")
        client = utr_accounts.restore(connection.cookies)
        try:
            profile = await utr_accounts.upstream(client, lambda utr: utr.get_profile())
        except HTTPException as exc:
            if exc.status_code != 409:
                raise
            connection.expires_at = utr_accounts.now()
            if already_renewed or not await utr_accounts.renew_connection(connection):
                raise
            client = utr_accounts.restore(connection.cookies)
            profile = await utr_accounts.upstream(client, lambda utr: utr.get_profile())
        if str(profile["player_id"]) != connection.player_id or str(profile["member_id"]) != connection.member_id:
            raise HTTPException(409, "UTR 账号与绑定档案不一致")
        label = profile["activity_rank_label"]
        if isinstance(label, str):
            label = re.sub(r"^World Activity Rank\s*:?\s*(?:Ages?\s+)?", "", label, flags=re.IGNORECASE)
        snapshot = {"rating": profile["rating"], "played": profile["played"], "won": profile["won"],
                    "lose": profile["lost"], "rank": profile["activity_rank"], "label": label}
        cookies = utr_accounts.cipher().encrypt(client.export_cookies())
        expires_at = utr_accounts.profile_expiry(client)
    except Exception as exc:
        await utr_alerts.notify(db, "战绩刷新", utr_alerts.error_reason(exc))
        return (await my_utr_record(current_user, db)).model_copy(update={"refresh_deferred": True})
    try:
        record = await import_utr_snapshot(db, current_user.id, snapshot, rating_range=profile["rating_range"])
    except ValueError as exc:
        await utr_alerts.notify(db, "战绩刷新", utr_alerts.error_reason(exc))
        return (await my_utr_record(current_user, db)).model_copy(update={"refresh_deferred": True})
    record.utr_synced_at = utr_accounts.now()
    connection.cookies = cookies
    connection.expires_at = expires_at
    if client.player_name:
        connection.player_name = client.player_name
    return await my_utr_record(current_user, db)


@router.get("/me/utr-record/matches", response_model=UtrMatchHistoryResponse)
async def my_utr_matches(
    page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=20),
    current_user: User = Depends(get_utr_record_user), db: AsyncSession = Depends(get_db),
):
    match, draw, team, member = TournamentMatch, TournamentDraw, TournamentTeam, TournamentTeamMember
    played_at = func.coalesce(match.scheduled_at, Tournament.start_time)
    query = (
        select(match, Tournament.id, Tournament.title, played_at, member.team_id, UtrScoreJob.result)
        .join(draw, draw.id == match.draw_id)
        .join(Tournament, Tournament.id == draw.tournament_id)
        .join(member, and_(member.draw_id == draw.id,
                          or_(member.team_id == match.team_a_id, member.team_id == match.team_b_id)))
        .outerjoin(UtrScoreJob, and_(UtrScoreJob.match_id == match.id, UtrScoreJob.status == "confirmed"))
        .where(member.user_id == current_user.id, Tournament.utr_certified.is_(True),
               draw.published_at.is_not(None), match.status == "completed")
    )
    total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = (await db.execute(query.order_by(played_at.desc(), match.id.desc())
                             .offset((page - 1) * page_size).limit(page_size))).all()
    opponent_ids = {m.team_b_id if m.team_a_id == my_team else m.team_a_id for m, _, _, _, my_team, _ in rows}
    opponent_rows = []
    if opponent_ids:
        opponent_rows = (await db.execute(
            select(team.id, team.name, User.id, User.nickname,
                   UtrConnection.player_id, UtrConnection.player_name)
            .select_from(team).join(member, member.team_id == team.id)
            .join(User, User.id == member.user_id)
            .outerjoin(UtrConnection, UtrConnection.user_id == User.id)
            .where(team.id.in_(opponent_ids)).order_by(member.id)
        )).all()
    missing = {user_id: utr_id for _, _, user_id, _, utr_id, name in opponent_rows if utr_id and not name}
    own = (await db.execute(select(UtrConnection.player_id, UtrConnection.player_name)
                            .where(UtrConnection.user_id == current_user.id))).one_or_none()
    if own and not own.player_name:
        missing[current_user.id] = own.player_id
    filled = await utr_accounts.fill_player_names(db, missing)
    opponents = {}
    for team_id, team_name, user_id, nickname, _, name in opponent_rows:
        opponents.setdefault(team_id, []).append(name or filled.get(user_id) or nickname or team_name)
    items = []
    for result, tournament_id, title, date, my_team, utr_result in rows:
        is_team_a = result.team_a_id == my_team
        opponent_id = result.team_b_id if is_team_a else result.team_a_id
        score = result.score
        if score and not is_team_a:
            score = " ".join(":".join(reversed(pair.split(":"))) for pair in score.split())
        outcome = "draw" if result.is_draw else "win" if result.winner_id == my_team else "loss"
        utr_result_id = (utr_result or {}).get("result_id")
        items.append(dict(id=result.id, tournament_id=tournament_id, tournament_title=title,
                          played_at=date, opponents=opponents.get(opponent_id, []),
                          score=score, outcome=outcome, walkover=result.walkover,
                          utr_result_id=str(utr_result_id) if utr_result_id is not None else None))
    return UtrMatchHistoryResponse(items=items, total=total, page=page, page_size=page_size,
                                   player_name=(own.player_name if own else None) or filled.get(current_user.id))


@router.get("/me/managed-tournaments", response_model=PaginatedResponse)
async def managed_tournaments(
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    from app.api.v1.tournaments import brief, organizer_profiles
    role = _v(current_user.role)
    managed = select(ClubMember.club_id).where(ClubMember.user_id == current_user.id)
    created = select(Tournament.id).where(Tournament.user_id == current_user.id)
    query = select(Tournament, Club.name).outerjoin(Club, Club.id == Tournament.club_id)
    if role != "platform_admin":
        scope = Tournament.id.in_(created)
        if role == "club_admin":
            scope = or_(scope, Tournament.club_id.in_(managed))
        query = query.where(scope)
    total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = (await db.execute(query.order_by(Tournament.created_at.desc(), Tournament.id.desc())
                            .offset((page - 1) * page_size).limit(page_size))).all()
    created_ids = set((await db.execute(created)).scalars().all())
    club_ids = set((await db.execute(managed)).scalars().all()) if role == "club_admin" else set()
    profiles = await organizer_profiles(db, [t.id for t, _ in rows])
    return PaginatedResponse(items=[dict(**brief(t), **profiles.get(t.id, {}), club_name=name,
        can_manage=t.id in created_ids or role == "platform_admin" or (role == "club_admin" and t.club_id in club_ids))
        for t, name in rows], total=total, page=page, page_size=page_size)


@router.get("/me/activity-records", response_model=PaginatedResponse)
@router.get("/me/activities", response_model=PaginatedResponse)
async def my_activities(
    kind: Literal["tournament", "post", "all"] = "tournament",
    relation: Literal["joined", "published"] = "joined",
    phase: Literal["all", "open", "ongoing", "ended", "review", "registration_closed"] = "all",
    keyword: str = Query("", max_length=128),
    page: int = Query(1, ge=1), page_size: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    """Filter the current user's indexed records before paginating; bracket data is lazy-loaded."""
    now = datetime.utcnow()
    keyword = keyword.strip()
    if kind != "all":
        model, query = _activity_records_query(kind, relation, phase, keyword, current_user.id, now)
        total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
        rows = (await db.execute(query.order_by(model.created_at.desc(), model.id.desc())
                                 .offset((page - 1) * page_size).limit(page_size))).all()
        items = await _activity_record_items(db, kind, rows)
        return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)

    queries = {
        item_kind: _activity_records_query(item_kind, relation, phase, keyword, current_user.id, now)
        for item_kind in ("tournament", "post")
    }
    candidates = union_all(*[
        query.with_only_columns(model.id, model.created_at, literal(item_kind).label("kind"))
        for item_kind, (model, query) in queries.items()
    ]).subquery()
    total = await db.scalar(select(func.count()).select_from(candidates)) or 0
    selected = (await db.execute(
        select(candidates.c.id, candidates.c.kind)
        .order_by(candidates.c.created_at.desc(), candidates.c.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).all()
    items_by_key = {}
    for item_kind, (model, query) in queries.items():
        ids = [row.id for row in selected if row.kind == item_kind]
        if ids:
            rows = (await db.execute(query.where(model.id.in_(ids)))).all()
            for item in await _activity_record_items(db, item_kind, rows):
                items_by_key[(item_kind, item["id"])] = item
    items = [items_by_key[(row.kind, row.id)] for row in selected if (row.kind, row.id) in items_by_key]
    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)


def _activity_records_query(kind, relation, phase, keyword, user_id, now):
    from app.services.activity_visibility import registration_closed_condition, tournament_phase_condition
    if kind == "tournament":
        event, registration = Tournament, TournamentRegistration
        owned = Tournament.user_id == user_id
        event_phase = tournament_phase_condition(now)
        query = select(Tournament, TournamentRegistration, event_phase.label("phase"), owned.label("owned")).outerjoin(
            TournamentRegistration, and_(TournamentRegistration.tournament_id == Tournament.id,
                                          TournamentRegistration.user_id == user_id))
        approval = TournamentRegistration.approval
    else:
        event, registration = MatchPost, MatchRegistration
        owned = MatchPost.user_id == user_id
        event_phase = case((registration_closed_condition("post", now), "ended"), else_="open")
        query = select(MatchPost, MatchRegistration, event_phase.label("phase"), owned.label("owned")).outerjoin(
            MatchRegistration, and_(MatchRegistration.post_id == MatchPost.id, MatchRegistration.user_id == user_id))
        approval = MatchRegistration.status
    query = query.where(owned if relation == "published" else registration.id.is_not(None))
    if keyword:
        search = event.title.contains(keyword, autoescape=True)
        number = keyword.lstrip("#")
        if number.isascii() and number.isdigit() and int(number) <= 9223372036854775807:
            search = or_(search, event.id == int(number))
        query = query.where(search)
    if phase == "review":
        query = query.where(approval == "pending", event_phase != "ended") if relation == "joined" else query.where(False)
    elif phase != "all": query = query.where(event_phase == phase)
    return event, query


async def _activity_record_items(db, kind, rows):
    items = []
    for e, r, event_phase_value, owner in rows:
        item = dict(id=e.id, activity_id=e.id, kind=kind, title=e.title, city=e.city,
            status=_v(e.status), phase=event_phase_value, can_manage=bool(owner), created_at=e.created_at)
        if kind == "tournament":
            item.update(start_time=e.start_time, end_time=e.end_time, address=e.address, cover_image=e.cover_image, level_required=e.level_required,
                registration_deadline=e.registration_deadline or e.start_time, registration_closed=e.registration_closed,
                current_participants=e.current_participants, max_participants=e.max_participants,
                draw_version=e.published_version, registration=dict(status=_v(r.status), approval=r.approval,
                admission=r.admission, payment=r.payment, requested_group=r.requested_group, review_reason=r.review_reason) if r else None)
        else:
            item.update(preferred_date=e.preferred_date, preferred_start=e.preferred_start,
                preferred_end=e.preferred_end, min_players=e.min_players, max_players=e.max_players, address=e.address, cover_image=(e.images or [None])[0],
                registration=dict(status=_v(r.status), review_reason=r.review_reason) if r else None)
        items.append(item)
    # The shared card uses the same public display data in discovery and personal lists.
    # Keep the user's relation, management flags and registration result above intact.
    if items:
        from app.api.v1 import posts, tournaments
        from app.services.activity_discovery import load_card_participants
        model, factory = (MatchPost, posts.discovery_query) if kind == 'post' else (Tournament, tournaments.discovery_query)
        card_rows = (await db.execute(factory().where(model.id.in_([item['id'] for item in items])))).all()
        public_cards = posts.discovery_items(card_rows) if kind == 'post' else await tournaments.discovery_items(db, card_rows)
        by_id = {card.id: card.model_dump() for card in public_cards} if kind == 'post' else {card['id']: card for card in public_cards}
        items = [{**by_id[item['id']], **item} for item in items]
        await load_card_participants(db, {(kind, item['id']): item for item in items})
    return items


@router.get("/me", response_model=UserMeResponse)
async def get_me(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(ClubMember.club_id).where(ClubMember.user_id == current_user.id)
    )
    club_ids = [row[0] for row in result.fetchall()]
    roles = []
    role = _v(current_user.role)
    if role == "platform_admin": roles.append("platform_admin")
    if role == "club_admin" or club_ids: roles.append("club_admin")
    if not roles: roles.append("user")
    return UserMeResponse(
        roles=roles,
        id=current_user.id,
        nickname=current_user.nickname,
        avatar_url=current_user.avatar_url,
        phone=current_user.phone,
        role=current_user.role.value if hasattr(current_user.role, 'value') else current_user.role,
        created_at=current_user.created_at,
        managed_club_ids=club_ids,
        ntrp_level=current_user.ntrp_level,
        rating_source="self_assessment" if getattr(current_user, "rating_assessment", None) else None,
    )


@router.put("/me")
async def update_me(
    req: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if req.nickname is not None:
        current_user.nickname = req.nickname
    if req.avatar_url is not None:
        current_user.avatar_url = req.avatar_url
    if req.phone is not None:
        current_user.phone = req.phone
    if "ntrp_level" in req.model_fields_set and req.ntrp_level != current_user.ntrp_level:
        current_user.ntrp_level = req.ntrp_level
        current_user.rating_assessment = None
        current_user.rating_assessed_at = None
    await db.commit()
    return {"msg": "ok"}


@router.get("/me/rating-questionnaire")
async def rating_questionnaire(current_user: User = Depends(get_current_user)):
    from app.services.rating_assessment import catalog
    return catalog()


@router.post("/me/rating-assessment", response_model=RatingAssessmentResponse)
async def submit_rating_assessment(
    req: RatingAssessmentRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services.rating_assessment import assess, VERSION
    ntrp = assess(req.mode, req.answers)
    current_user.ntrp_level = ntrp
    current_user.rating_assessment = {"version": VERSION, "mode": req.mode, "answers": req.answers}
    current_user.rating_assessed_at = datetime.utcnow()
    await db.commit()
    return RatingAssessmentResponse(ntrp_level=ntrp)


@router.get("/me/notifications", response_model=PaginatedResponse)
async def my_notifications(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    offset = (page - 1) * page_size
    result = await db.execute(
        select(Notification)
        .where(Notification.user_id == current_user.id)
        .order_by(Notification.created_at.desc())
        .offset(offset).limit(page_size)
    )
    items = result.scalars().all()
    count_result = await db.execute(
        select(Notification).where(Notification.user_id == current_user.id)
    )
    total = len(count_result.scalars().all())
    return PaginatedResponse(
        items=[NotificationBrief.model_validate(n) for n in items],
        total=total, page=page, page_size=page_size,
    )


@router.get("/me/notifications/{notification_id:int}", response_model=NotificationBrief)
async def get_notification(
    notification_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == current_user.id,
        )
    )
    notif = result.scalar_one_or_none()
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")
    return NotificationBrief.model_validate(notif)


@router.put("/me/notifications/{notification_id:int}/read")
async def mark_notification_read(
    notification_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == current_user.id,
        )
    )
    notif = result.scalar_one_or_none()
    if not notif:
        raise HTTPException(status_code=404, detail="Notification not found")
    notif.is_read = True
    await db.commit()
    return {"msg": "ok"}


@router.put("/me/notifications/read-all")
async def mark_all_notifications_read(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await db.execute(
        update(Notification)
        .where(Notification.user_id == current_user.id, Notification.is_read == False)
        .values(is_read=True)
    )
    return {"msg": "ok"}


@router.get("/me/notifications/unread-count")
async def unread_notification_count(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(func.count(Notification.id)).where(
            Notification.user_id == current_user.id,
            Notification.is_read == False,
        )
    )
    return {"count": result.scalar() or 0}


@router.get("/me/bookings", response_model=PaginatedResponse)
async def my_bookings(
    status: str = Query(None),
    order_no: str = Query(None, max_length=64),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(
            BookingOrder,
            Venue.name.label("venue_name"),
            Club.name.label("club_name"),
        )
        .join(Venue, BookingOrder.venue_id == Venue.id)
        .join(Club, BookingOrder.club_id == Club.id)
        .where(BookingOrder.user_id == current_user.id)
        .where(BookingOrder.business_type == "booking")
    )

    count_query = select(func.count(BookingOrder.id)).where(
        BookingOrder.user_id == current_user.id,
        BookingOrder.business_type == "booking",
    )

    if status:
        try:
            order_status = OrderStatus(status)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid status")
        query = query.where(BookingOrder.status == order_status)
        count_query = count_query.where(BookingOrder.status == order_status)

    # 微信「订单管理」的订单详情页路径会带 ?orderNo=${商品订单号}，
    # 该占位符由微信替换成下单时的商户订单号（即 order_no），据此定位单条订单。
    if order_no:
        query = query.where(BookingOrder.order_no == order_no)
        count_query = count_query.where(BookingOrder.order_no == order_no)

    total_result = await db.execute(count_query)
    total = total_result.scalar() or 0

    offset = (page - 1) * page_size
    result = await db.execute(
        query.order_by(BookingOrder.created_at.desc()).offset(offset).limit(page_size)
    )
    rows = result.all()

    items = []
    for row in rows:
        order = row[0]
        # Load full consecutive slot range for display
        slot_ids = order.slot_ids
        slots_result = await db.execute(
            select(VenueTimeSlot).where(VenueTimeSlot.id.in_(slot_ids))
        )
        slots = sorted(slots_result.scalars().all(), key=lambda s: s.start_time)
        first_slot = slots[0] if slots else None
        last_slot = slots[-1] if slots else None
        items.append(
            BookingDetail(
                id=order.id,
                order_no=order.order_no,
                user_id=order.user_id,
                venue_id=order.venue_id,
                slot_ids=order.slot_ids,
                club_id=order.club_id,
                amount=order.amount,
                status=_v(order.status),
                payment_time=order.payment_time,
                wx_transaction_id=order.wx_transaction_id,
                cancel_reason=order.cancel_reason,
                cancel_time=order.cancel_time,
                created_at=order.created_at,
                venue_name=row.venue_name,
                club_name=row.club_name,
                slot_date=first_slot.date if first_slot else None,
                slot_start=first_slot.start_time if first_slot else None,
                slot_end=last_slot.end_time if last_slot else None,
            )
        )

    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)


@router.get("/me/posts", response_model=PaginatedResponse)
async def my_posts(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(MatchPost, User.nickname, User.avatar_url, Club.name,
               func.count(MatchRegistration.id))
        .join(User, MatchPost.user_id == User.id)
        .outerjoin(Club, MatchPost.club_id == Club.id)
        .outerjoin(MatchRegistration, (MatchRegistration.post_id == MatchPost.id)
                   & MatchRegistration.status.in_(("pending", "approved")))
        .where(MatchPost.user_id == current_user.id)
        .group_by(MatchPost.id)
        .order_by(MatchPost.created_at.desc())
    )
    count_q = select(func.count(MatchPost.id)).where(MatchPost.user_id == current_user.id)
    total_r = await db.execute(count_q)
    total = total_r.scalar() or 0
    offset = (page - 1) * page_size
    result = await db.execute(query.offset(offset).limit(page_size))
    rows = result.all()
    items = []
    for row in rows:
        post, nickname, avatar, club_name, reg_count = row
        items.append(PostBrief(
            id=post.id, club_id=post.club_id, user_id=post.user_id,
            title=post.title, sport_type=post.sport_type,
            preferred_date=post.preferred_date,
            preferred_start=post.preferred_start,
            preferred_end=post.preferred_end,
            max_players=post.max_players, min_players=post.min_players,
            level_required=post.level_required,
            status=post.status.value,
            created_at=post.created_at,
            user_nickname=nickname, user_avatar=avatar,
            club_name=club_name, registration_count=reg_count or 0,
            venue_id=post.venue_id, booking_id=post.booking_id,
            price=post.price, notes=post.notes,
            images=post.images, approval_required=post.approval_required,
        ))
    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)


@router.get("/me/post-registrations", response_model=PaginatedResponse)
async def my_post_registrations(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(MatchRegistration, MatchPost, Club.name)
        .join(MatchPost, MatchPost.id == MatchRegistration.post_id)
        .outerjoin(Club, Club.id == MatchPost.club_id)
        .where(MatchRegistration.user_id == current_user.id)
    )
    total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = (await db.execute(
        query.order_by(MatchRegistration.created_at.desc(), MatchRegistration.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).all()
    items = [MyPostRegistration(
        id=reg.id, activity_id=post.id, post_id=post.id, user_id=reg.user_id,
        status=_v(reg.status), message=reg.message, created_at=reg.created_at,
        post_title=post.title, post_status=_v(post.status),
        preferred_date=post.preferred_date, preferred_start=post.preferred_start,
        preferred_end=post.preferred_end, club_id=post.club_id, club_name=club_name,
    ) for reg, post, club_name in rows]
    return PaginatedResponse(items=items, total=total, page=page, page_size=page_size)


@router.get('/me/tournaments', response_model=PaginatedResponse)
async def my_tournaments(page: int = Query(1,ge=1),page_size: int = Query(20,ge=1,le=50),current_user: User = Depends(get_current_user),db: AsyncSession = Depends(get_db)):
    """Read current published versions; never copy stale brackets into personal records."""
    from app.models.models import Tournament, TournamentRegistration
    from app.api.v1.tournaments import get_tournament, get_draw
    from app.services.tournament_engine import personal_position
    query=select(Tournament).join(TournamentRegistration,TournamentRegistration.tournament_id==Tournament.id).where(TournamentRegistration.user_id==current_user.id)
    total=(await db.execute(select(func.count()).select_from(query.subquery()))).scalar() or 0
    events=(await db.execute(query.order_by(Tournament.start_time.desc(),Tournament.id.desc()).offset((page-1)*page_size).limit(page_size))).scalars().all()
    items=[]
    for t in events:
        detail=await get_tournament(t.id,current_user,db)
        if detail['draw_version'] != t.published_version:
            if t.published_version:
                detail.update(await get_draw(t.id,t.published_version,current_user,db))
            else:detail.update(teams=[],matches=[])
        provisional = not t.published_version and bool(detail.get('participant_preview'))
        if provisional:detail.update(teams=detail['participant_preview']['teams'],matches=detail['participant_preview']['matches'])
        items.append(dict(id=t.id,activity_id=t.id,title=t.title,start_time=t.start_time,status=_v(t.status),draw_version=t.published_version,
                          provisional=provisional,registration=detail['my_registration'],teams=detail['teams'],registrations=detail['registrations'],
                          my_draw=personal_position(detail['teams'],detail['matches'],current_user.id)))
    return PaginatedResponse(items=items,total=total,page=page,page_size=page_size)


@router.get("/me/registrations", response_model=PaginatedResponse)
async def my_registrations(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return the authenticated user's match and tournament registrations."""
    matches = select(
        MatchRegistration.id.label("id"),
        literal("match_post").label("ref_type"),
        MatchPost.id.label("ref_id"),
        MatchPost.title.label("title"),
        MatchPost.preferred_date.label("preferred_date"),
        MatchPost.preferred_start.label("preferred_start"),
        cast(MatchRegistration.status, String).label("status"),
        MatchRegistration.created_at.label("created_at"),
    ).join(MatchPost, MatchRegistration.post_id == MatchPost.id).where(
        MatchRegistration.user_id == current_user.id
    )
    tournaments = select(
        TournamentRegistration.id.label("id"),
        literal("tournament").label("ref_type"),
        Tournament.id.label("ref_id"),
        Tournament.title.label("title"),
        func.date(Tournament.start_time).label("preferred_date"),
        func.time(Tournament.start_time).label("preferred_start"),
        cast(TournamentRegistration.status, String).label("status"),
        TournamentRegistration.created_at.label("created_at"),
    ).join(Tournament, TournamentRegistration.tournament_id == Tournament.id).where(
        TournamentRegistration.user_id == current_user.id
    )
    registrations = union_all(matches, tournaments).subquery()
    total = (await db.execute(select(func.count()).select_from(registrations))).scalar() or 0
    result = await db.execute(
        select(registrations).order_by(
            registrations.c.created_at.desc(), registrations.c.ref_type, registrations.c.id.desc()
        ).offset((page - 1) * page_size).limit(page_size)
    )
    return PaginatedResponse(
        items=[dict(row) for row in result.mappings().all()],
        total=total, page=page, page_size=page_size,
    )
