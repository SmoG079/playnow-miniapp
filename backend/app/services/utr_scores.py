"""Transactional score queue and serial confirmation with verified UTR receipts."""
from datetime import timedelta, timezone
from uuid import uuid4

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from sqlalchemy import and_, delete, or_, select
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.models.models import TournamentRegistration, TournamentTeamMember, UtrConnection, UtrScoreJob, UtrSignup
from app.services import utr_accounts as accounts
from app.services.utr_website.client import UTR, UTRAuthError, UTRHTTPError, UTRError, _score_date, _score_payload


async def authorize_registration(db, user_id, consent):
    if not accounts.available():
        raise HTTPException(503, "UTR 赛事报名暂未开放")
    if not consent:
        raise HTTPException(409, "请确认 UTR 档案和本赛事报分授权")
    connection = await db.get(UtrConnection, user_id, with_for_update=True)
    if not accounts.ready(connection):
        raise HTTPException(409, "请绑定或重新登录 UTR 后报名")
    return connection.player_id


async def score_edit_guard(db, match_id):
    job = await db.get(UtrScoreJob, match_id, with_for_update=True)
    if job and job.status != "queued":
        raise HTTPException(409, "UTR 已开始处理此比分，请先核对外部赛果")
    return job


async def prepare_score(db, event, draw, match, req, score):
    job = await score_edit_guard(db, match.id)
    if req.walkover or req.is_draw:
        if job:
            await db.delete(job)
        return "local_only"
    if not accounts.available():
        raise HTTPException(503, "UTR 比分提交暂未开放")
    sides = (
        (req.winner_id, "winner"),
        (match.team_b_id if req.winner_id == match.team_a_id else match.team_a_id, "loser"),
    )
    rows = (await db.execute(
        select(TournamentTeamMember, TournamentRegistration)
        .join(TournamentRegistration, and_(
            TournamentTeamMember.user_id == TournamentRegistration.user_id,
            TournamentRegistration.tournament_id == event.id,
        ))
        .where(TournamentTeamMember.draw_id == draw.id,
               TournamentTeamMember.team_id.in_([team for team, _ in sides]))
        .order_by(TournamentTeamMember.id)
    )).all()
    participants = {}
    team_type = "S" if (event.config or {}).get("discipline") == "singles" else "D"
    count = 1 if team_type == "S" else 2
    for team, prefix in sides:
        team_regs = [reg for member, reg in rows if member.team_id == team]
        if len(team_regs) != count or any(not (r.utr_player_id and r.utr_authorized_at) for r in team_regs):
            raise HTTPException(409, "对阵选手尚未完成 UTR 绑定与赛事授权")
        for index, reg in enumerate(team_regs, 1):
            participants[f"{prefix}{index}"] = {"user_id": reg.user_id, "player_id": reg.utr_player_id}

    sets = [tuple(map(int, s.split(":"))) for s in score.split()]
    if req.winner_id != match.team_a_id:
        sets = [(b, a) for a, b in sets]
    required = {i for i, scores in enumerate(sets, 1) if set(scores) == {6, 7}}
    if required != req.utr_tiebreaks.keys():
        raise HTTPException(422, "请填写每个 7:6 盘的抢七负方分数")
    when = match.scheduled_at or accounts.now()
    if when > accounts.now():
        when = accounts.now()
    try:
        payload = _score_payload(
            _score_date(when.replace(tzinfo=timezone.utc)), team_type,
            {slot: int(player["player_id"]) for slot, player in participants.items()},
            sets, False, req.utr_tiebreaks,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if job is None:
        job = UtrScoreJob(match_id=match.id, status="queued")
        db.add(job)
    job.payload, job.participants = payload, participants
    job.updated_at = accounts.now()
    return "queued"


async def statuses(db, matches):
    if not matches:
        return {}
    jobs = (await db.scalars(select(UtrScoreJob).where(UtrScoreJob.match_id.in_([m.id for m in matches])))).all()
    return {job.match_id: {
        "status": job.status,
        "confirmed": sum(state == "accepted" for state in (job.result or {}).get("statuses", {}).values()),
        "players": len(job.participants),
    } for job in jobs}


def report_client():
    encrypted = get_settings().UTR_REPORT_SESSION.get_secret_value().encode()
    try:
        return UTR(cookies=accounts.cipher().decrypt(encrypted))
    except (InvalidToken, ValueError):
        raise UTRAuthError("报分账号会话无效") from None


async def player_connection(db, user_id, player_id):
    connection = await db.get(UtrConnection, user_id)
    if accounts.ready(connection) and connection.player_id == player_id:
        return connection
    return None


async def claim_job(db):
    clock = accounts.now()
    stale = clock - timedelta(minutes=5)
    job = await db.scalar(select(UtrScoreJob).where(or_(
        UtrScoreJob.status.in_(("queued", "confirming")),
        and_(UtrScoreJob.status.in_(("reporting", "accepting", "report_unknown", "confirm_unknown", "wait_login")),
             UtrScoreJob.updated_at <= stale),
    )).order_by(UtrScoreJob.updated_at, UtrScoreJob.match_id).limit(1).with_for_update(skip_locked=True))
    if not job:
        return None
    previous = job.status
    job.updated_at = clock
    slot = job.working_slot
    cookies = None
    if previous in ("queued", "reporting", "report_unknown"):
        job.status = "reporting"
    else:
        if not slot:
            slot = next((key for key in job.participants if job.result["statuses"][key] != "accepted"), None)
        if not slot:
            job.status = "confirmed" if job.result["finalized"] else "confirm_unknown"
            if not job.result["finalized"]:
                slot = next(iter(job.participants))
                job.working_slot = slot
            await db.commit()
            return None
        player = job.participants[slot]
        connection = await player_connection(db, player["user_id"], player["player_id"])
        if connection is None:
            job.status = "wait_login" if previous in ("confirming", "wait_login") else "confirm_unknown"
            job.working_slot = slot
            await db.commit()
            return None
        cookies = connection.cookies
        job.status, job.working_slot = "accepting", slot
    job.claim_id = uuid4().hex
    claim = (job.match_id, previous, job.status, job.claim_id, job.payload, job.result, slot, cookies)
    await db.commit()
    return claim


def deliver(previous, payload, saved, slot, cookies):
    if cookies is None:
        with report_client() as client:
            return client.report_score(payload) if previous == "queued" else client.reconcile_score(payload)
    with accounts.restore(cookies) as client:
        return client.confirm_score(saved, slot, reconcile_only=previous in ("accepting", "confirm_unknown"))


async def process_next(db):
    claim = await claim_job(db)
    if claim is None:
        return False
    match_id, previous, state, claim_id, payload, saved, slot, cookies = claim
    result, auth_error, refused = None, False, False
    try:
        result = await run_in_threadpool(deliver, previous, payload, saved, slot, cookies)
    except UTRAuthError:
        auth_error = True
    except UTRHTTPError as exc:
        refused = exc.status_code in (400, 403, 409, 422)
        auth_error = exc.status_code == 401
        if exc.status_code == 429:
            delay = exc.retry_after or ""
            seconds = int(delay) if delay.isdecimal() and len(delay) < 10 else 300
            job = await db.get(UtrScoreJob, match_id, with_for_update=True, populate_existing=True)
            if job and (job.status, job.claim_id) == (state, claim_id):
                # A confirmed rate-limit response means the write was rejected.
                job.status = previous
                if previous in ("queued", "confirming"):
                    job.status = "report_unknown" if previous == "queued" else "confirm_unknown"
                job.claim_id = None
                job.updated_at = accounts.now() + timedelta(seconds=max(seconds, 300))
                await db.commit()
            return True
    except (UTRError, HTTPException):
        pass

    job = await db.get(UtrScoreJob, match_id, with_for_update=True, populate_existing=True)
    if not job or (job.status, job.claim_id) != (state, claim_id):
        await db.rollback()
        return True
    if result is not None:
        job.result = result
        job.working_slot = None
        if result["is_rejected"]:
            job.status = "needs_review"
        elif result["finalized"]:
            job.status = "confirmed"
        elif slot and previous in ("accepting", "confirm_unknown") and result["statuses"][slot] != "accepted":
            job.working_slot = slot
            job.status = "confirm_unknown"
        else:
            job.status = "confirming"
    elif slot:
        if auth_error and previous in ("confirming", "wait_login"):
            player = job.participants[slot]
            connection = await db.get(UtrConnection, player["user_id"], with_for_update=True)
            if connection and connection.cookies == cookies:
                connection.expires_at = accounts.now()
            job.status = "wait_login"
        else:
            job.status = "needs_review" if refused else "confirm_unknown"
    else:
        job.status = "needs_review" if refused else "report_unknown"
    job.claim_id = None
    job.updated_at = accounts.now()
    await db.commit()
    return True


async def maintain(factory):
    if not accounts.available():
        return
    async with factory() as db:
        await db.execute(delete(UtrSignup).where(UtrSignup.expires_at <= accounts.now()))
        await db.commit()
        for _ in range(12):
            if not await process_next(db):
                break
