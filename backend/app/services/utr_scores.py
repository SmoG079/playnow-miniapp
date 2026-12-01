"""Transactional score queue and serial confirmation with verified UTR receipts."""
from datetime import timedelta, timezone
from uuid import uuid4

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from sqlalchemy import and_, delete, or_, select
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.models.models import TournamentDraw, TournamentMatch, TournamentRegistration, TournamentTeamMember, UtrConnection, UtrScoreJob, UtrSignup
from app.services import utr_accounts as accounts, utr_alerts
from app.services.utr_website.client import UTR, UTRAuthError, UTRHTTPError, _score_date, _score_payload


RETRYABLE = {"report_refused", "confirm_refused", "report_unknown", "confirm_unknown", "wait_login"}
REPORT_WRITES = ("queued", "report_retry")
CONFIRM_WRITES = ("confirming", "confirm_retry", "wait_login")


async def notify_failure(db, job, operation, reason):
    tournament_id = await db.scalar(select(TournamentDraw.tournament_id)
        .join(TournamentMatch, TournamentMatch.draw_id == TournamentDraw.id)
        .where(TournamentMatch.id == job.match_id))
    if tournament_id is not None:
        await utr_alerts.notify(db, operation, reason, tournament_id=tournament_id, match_id=job.match_id)


async def retry_score(db, match_id):
    job = await db.get(UtrScoreJob, match_id, with_for_update=True)
    if not job or job.status not in RETRYABLE:
        raise HTTPException(409, "当前场次没有可补处理的 UTR 记录")
    if job.status == "report_refused":
        job.status = "report_retry"
    elif job.status == "confirm_refused":
        job.status = "confirm_retry"
    job.claim_id = None
    job.updated_at = accounts.now() - timedelta(minutes=5)
    return job.status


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
    if not accounts.available():
        await utr_alerts.notify(db, "比分提交", "UTR 报分配置暂不可用",
                                tournament_id=event.id, match_id=match.id)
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
        and_(UtrScoreJob.status.in_((*REPORT_WRITES, "confirming", "confirm_retry")), UtrScoreJob.updated_at <= clock),
        and_(UtrScoreJob.status.in_(("reporting", "accepting", "report_unknown", "confirm_unknown", "wait_login")),
             UtrScoreJob.updated_at <= stale),
    )).order_by(UtrScoreJob.updated_at, UtrScoreJob.match_id).limit(1).with_for_update(skip_locked=True))
    if not job:
        return None
    previous = job.status
    job.updated_at = clock
    slot = job.working_slot
    cookies = None
    if previous in (*REPORT_WRITES, "reporting", "report_unknown"):
        job.status = "reporting"
    else:
        if not slot:
            slot = next((key for key in job.participants if job.result["statuses"][key] != "accepted"), None)
        if not slot:
            job.status = "confirmed" if job.result["finalized"] else "confirm_unknown"
            if not job.result["finalized"]:
                slot = next(iter(job.participants))
                job.working_slot = slot
                await notify_failure(db, job, "对手确认", "参赛者确认齐全，UTR 尚未返回最终赛果")
            await db.commit()
            return None
        player = job.participants[slot]
        connection = await player_connection(db, player["user_id"], player["player_id"])
        if connection is None:
            job.status = "wait_login" if previous in CONFIRM_WRITES else "confirm_unknown"
            job.working_slot = slot
            await notify_failure(db, job, "对手确认", "参赛者会话不可用，等待本人重新登录")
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
            if previous == "queued":
                return client.report_score(payload)
            found = client.reconcile_score(payload)
            return client.report_score(payload) if found is None and previous == "report_retry" else found
    with accounts.restore(cookies) as client:
        if previous == "confirm_retry":
            current = client.confirm_score(saved, slot, reconcile_only=True)
            if current is None or current["is_rejected"]:
                return current
            return client.confirm_score(current, slot)
        return client.confirm_score(saved, slot, reconcile_only=previous in ("accepting", "confirm_unknown"))


async def process_next(db):
    claim = await claim_job(db)
    if claim is None:
        return False
    match_id, previous, state, claim_id, payload, saved, slot, cookies = claim
    result, failure = None, None
    try:
        result = await run_in_threadpool(deliver, previous, payload, saved, slot, cookies)
    except Exception as exc:
        failure = exc

    job = await db.get(UtrScoreJob, match_id, with_for_update=True, populate_existing=True)
    if not job or (job.status, job.claim_id) != (state, claim_id):
        await db.rollback()
        return True
    operation = "对手确认" if slot else "比分提交"
    reason = None
    retry_delay = timedelta()
    status_code = failure.status_code if isinstance(failure, UTRHTTPError) else None
    auth_error = isinstance(failure, UTRAuthError) or status_code == 401
    refused = status_code in (400, 403, 409, 422)
    if status_code == 429:
        delay = failure.retry_after or ""
        seconds = int(delay) if delay.isdecimal() and len(delay) < 10 else 300
        retry_delay = timedelta(seconds=max(seconds, 300))
        job.status = previous
        job.working_slot = slot
        reason = "UTR 限流，任务将按等待时间继续处理"
    elif result is not None:
        job.result = result
        job.working_slot = None
        if result["is_rejected"]:
            job.status = "needs_review"
            reason = "UTR 赛果标记为拒绝，需先核对官网记录"
        elif result["finalized"]:
            job.status = "confirmed"
        elif slot and previous in ("accepting", "confirm_unknown") and result["statuses"][slot] != "accepted":
            job.working_slot = slot
            job.status = "confirm_unknown"
            reason = "UTR 仍未确认此参赛者的回执"
        else:
            job.status = "confirming"
    elif slot:
        if auth_error and previous in CONFIRM_WRITES:
            player = job.participants[slot]
            connection = await db.get(UtrConnection, player["user_id"], with_for_update=True)
            if connection and connection.cookies == cookies:
                connection.expires_at = accounts.now()
            job.status = "wait_login"
        else:
            job.status = "confirm_refused" if refused and previous in CONFIRM_WRITES else "confirm_unknown"
    else:
        job.status = "report_refused" if (refused or auth_error) and previous in REPORT_WRITES else "report_unknown"
    if result is None and reason is None:
        reason = utr_alerts.error_reason(failure) if failure else "尚未取得可核实的 UTR 回执"
    job.claim_id = None
    job.updated_at = accounts.now() + retry_delay
    if reason:
        await notify_failure(db, job, operation, reason)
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
