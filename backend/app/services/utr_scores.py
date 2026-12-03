"""Transactional score queue and serial confirmation with verified UTR receipts."""
from datetime import timedelta, timezone
from hashlib import sha256
import json
from uuid import uuid4

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from sqlalchemy import and_, delete, or_, select
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.models.models import TournamentDraw, TournamentMatch, TournamentRegistration, TournamentTeamMember, UtrConnection, UtrScoreJob, UtrSignup
from app.services import utr_accounts as accounts, utr_alerts
from app.services.utr_website.client import UTR, UTRAuthError, UTRError, UTRHTTPError, _score_date, _score_payload


RETRYABLE = {"report_refused", "confirm_refused", "report_unknown", "confirm_unknown", "wait_login"}
REPORT_WRITES = ("queued", "report_retry")
CONFIRM_WRITES = ("confirming", "confirm_retry", "wait_login")


async def notify_failure(db, job, operation, reason):
    tournament_id = await db.scalar(select(TournamentDraw.tournament_id)
        .join(TournamentMatch, TournamentMatch.draw_id == TournamentDraw.id)
        .where(TournamentMatch.id == job.match_id))
    if tournament_id is not None:
        await utr_alerts.notify(db, operation, reason, tournament_id=tournament_id, match_id=job.match_id)


async def retry_score(db, match_id, receipt_id=None):
    job = await db.get(UtrScoreJob, match_id, with_for_update=True)
    if not job or job.status not in RETRYABLE:
        raise HTTPException(409, "当前场次没有可补处理的 UTR 记录")
    if receipt_id is not None:
        if job.status != "report_unknown":
            raise HTTPException(409, "只有回执未核实的报分任务可以关联赛果 ID")
        job.payload = {**job.payload, "_receipt_id": receipt_id}
    if job.status == "report_refused":
        job.status = "report_retry"
    elif job.status == "confirm_refused":
        job.status = "confirm_retry"
    job.claim_id = None
    job.updated_at = accounts.now() - timedelta(minutes=5)
    return job.status


async def registration_player_id(db, user_id):
    connection = await db.get(UtrConnection, user_id, with_for_update=True)
    if connection is None:
        raise HTTPException(409, "请绑定 UTR 账号后报名")
    return connection.player_id


async def score_edit_guard(db, match_id):
    job = await db.get(UtrScoreJob, match_id, with_for_update=True)
    if job and job.status != "draft":
        raise HTTPException(409, "UTR 已开始处理此比分，请先核对外部赛果")
    return job


def draft_token(job):
    score = {key: value for key, value in job.payload.items() if not key.startswith("_")}
    return sha256(json.dumps(score, sort_keys=True).encode()).hexdigest()


async def submit_draft(db, event, match, token):
    job = await db.get(UtrScoreJob, match.id, with_for_update=True)
    if job is None or draft_token(job) != token:
        raise HTTPException(409, "比分已变化，请刷新核对后再提交")
    if job.status != "draft":
        return job.status
    job.status = "queued"
    job.updated_at = accounts.now()
    if not accounts.available():
        await utr_alerts.notify(db, "比分提交", "UTR 报分配置暂不可用",
                                tournament_id=event.id, match_id=match.id)
    return job.status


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
    # A tournament certified after registration can have players without a saved UTR ID.
    missing_ids = {reg.user_id for _, reg in rows if not reg.utr_player_id}
    if missing_ids:
        bindings = (await db.execute(select(UtrConnection.user_id, UtrConnection.player_id)
            .where(UtrConnection.user_id.in_(missing_ids)))).all()
        player_ids = dict(bindings)
        for _, reg in rows:
            if not reg.utr_player_id and reg.user_id in player_ids:
                reg.utr_player_id = player_ids[reg.user_id]

    participants = {}
    team_type = "S" if (event.config or {}).get("discipline") == "singles" else "D"
    count = 1 if team_type == "S" else 2
    for team, prefix in sides:
        team_regs = [reg for member, reg in rows if member.team_id == team]
        if len(team_regs) != count or any(not r.utr_player_id for r in team_regs):
            if job:
                await db.delete(job)
            await utr_alerts.notify(db, "比分提交", "对阵选手缺少已绑定的 UTR 球员档案",
                                    tournament_id=event.id, match_id=match.id)
            return "local_only"
        for index, reg in enumerate(team_regs, 1):
            participants[f"{prefix}{index}"] = {"user_id": reg.user_id, "player_id": reg.utr_player_id}

    sets = [tuple(map(int, s.split(":"))) for s in score.split()]
    if req.winner_id != match.team_a_id:
        sets = [(b, a) for a, b in sets]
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
        job = UtrScoreJob(match_id=match.id, status="draft")
        db.add(job)
    job.payload, job.participants = payload, participants
    job.updated_at = accounts.now()
    return "draft"


async def statuses(db, matches):
    if not matches:
        return {}
    jobs = (await db.scalars(select(UtrScoreJob).where(UtrScoreJob.match_id.in_([m.id for m in matches])))).all()
    return {job.match_id: {
        "status": job.status,
        "confirmed": sum(state == "accepted" for state in (job.result or {}).get("statuses", {}).values()),
        "players": len(job.participants),
        **({"draft_token": draft_token(job)} if job.status == "draft" else {}),
    } for job in jobs}


def report_client():
    encrypted = get_settings().UTR_REPORT_SESSION.get_secret_value().encode()
    try:
        return UTR(cookies=accounts.cipher().decrypt(encrypted))
    except (InvalidToken, ValueError):
        raise UTRAuthError("报分账号会话无效") from None


async def player_connection(db, user_id, player_id):
    connection = await db.get(UtrConnection, user_id, with_for_update=True, populate_existing=True)
    if connection and connection.player_id == player_id and (
        accounts.ready(connection) or await accounts.renew_connection(connection)
    ):
        return connection
    return None


def score_snapshot(cookies, payload, player_id):
    with accounts.restore(cookies) as client:
        return client.existing_score_ids(payload, int(player_id))


async def other_unverified_report(db, job):
    same_score = (
        UtrScoreJob.payload[key].as_string() == job.payload[key]
        for key in ("teamType", "winnerSet1", "winnerSet2", "winnerSet3", "loserSet1", "loserSet2", "loserSet3")
    )
    same_players = (
        UtrScoreJob.payload[slot]["id"].as_integer() == job.payload[slot]["id"]
        for slot in job.participants
    )
    return await db.scalar(select(UtrScoreJob.match_id).where(
        UtrScoreJob.match_id != job.match_id, UtrScoreJob.status.in_(("reporting", "report_unknown")),
        *same_score, *same_players,
    ).limit(1))


async def reporting_cookies(db, job, previous):
    context = job.payload.get("_report")
    if context is None and previous not in REPORT_WRITES:
        return None  # Older in-flight submissions were made by the configured reporter.
    candidates = (context["slot"],) if context else job.participants
    for slot in candidates:
        player = job.participants[slot]
        connection = await player_connection(db, player["user_id"], player["player_id"])
        if connection is None:
            continue
        if context is None:
            if await other_unverified_report(db, job):
                raise HTTPException(409, "同一对阵已有相同比分等待核对，当前比分已保留")
            try:
                existing = await run_in_threadpool(score_snapshot, connection.cookies, job.payload, player["player_id"])
            except UTRAuthError:
                connection.expires_at = accounts.now()
                if not await accounts.renew_connection(connection):
                    continue
                existing = await run_in_threadpool(score_snapshot, connection.cookies, job.payload, player["player_id"])
            job.payload = {**job.payload, "_report": {"slot": slot, "player_id": int(player["player_id"]), "existing": existing}}
        return connection.cookies
    raise UTRAuthError("场上选手的 UTR 会话不可用")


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
        try:
            cookies = await reporting_cookies(db, job, previous)
        except (UTRError, HTTPException) as exc:
            job.updated_at = clock + timedelta(minutes=5)
            reason = exc.detail if isinstance(exc, HTTPException) else utr_alerts.error_reason(exc)
            await notify_failure(db, job, "比分提交", reason)
            await db.commit()
            return None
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
            await notify_failure(db, job, "对手确认", "参赛者 UTR 会话续期未成功，比分已保留")
            await db.commit()
            return None
        cookies = connection.cookies
        job.status, job.working_slot = "accepting", slot
    job.claim_id = uuid4().hex
    claim = (job.match_id, previous, job.status, job.claim_id, job.payload, job.result, slot, cookies)
    await db.commit()
    return claim


def deliver(previous, payload, saved, slot, cookies):
    if slot is None:
        score = dict(payload)
        context = score.pop("_report", None)
        receipt = score.pop("_receipt_id", None)
        with (accounts.restore(cookies) if cookies is not None else report_client()) as client:
            existing = context["existing"] if context else None
            if previous != "queued" or receipt is not None:
                found = client.reconcile_score(score, receipt, existing_ids=existing)
                if found is not None or receipt is not None or previous != "report_retry":
                    return found
            return client.report_score(score, existing_ids=existing, player_id=context["player_id"])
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
        if auth_error:
            player = job.participants[slot]
            connection = await db.get(UtrConnection, player["user_id"], with_for_update=True, populate_existing=True)
            if connection and connection.cookies == cookies:
                connection.expires_at = accounts.now()
            job.status = "wait_login" if previous in CONFIRM_WRITES else "confirm_unknown"
        else:
            job.status = "confirm_refused" if refused and previous in CONFIRM_WRITES else "confirm_unknown"
    else:
        if auth_error and cookies is not None:
            player = job.participants[payload["_report"]["slot"]]
            connection = await db.get(UtrConnection, player["user_id"], with_for_update=True, populate_existing=True)
            if connection and connection.cookies == cookies:
                connection.expires_at = accounts.now()
            retry_delay = timedelta(minutes=5)
        if previous not in REPORT_WRITES or not (refused or auth_error):
            job.status = "report_unknown"
        else:
            job.status = "report_retry" if auth_error and cookies is not None else "report_refused"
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
