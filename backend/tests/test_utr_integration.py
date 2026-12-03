"""UTR integration tests use disposable SQLite and simulated upstream responses."""
import json
from datetime import timedelta

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from requests import Response
from requests.cookies import create_cookie
from sqlalchemy import select

from app.api.v1 import tournaments, users, utr
from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import create_access_token
from app.models.models import Notification, Tournament, TournamentRegistration, TournamentTeamMember, User, UtrConnection, UtrScoreJob, UtrSignup
from app.schemas.tournament import DrawCommand, ResultCommand, RegistrationCommand, TournamentConfig, UtrSubmitCommand, VersionCommand
from app.services import utr_accounts, utr_scores
from app.services.utr_profile import normalize_name, normalize_region
from app.services.utr_website.client import UTR, UTRHTTPError, _score_payload
from tests.test_tournaments import db, event, register, draw_at_cutoff


@pytest.fixture
def enable_utr(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "UTR_ENABLED", True)
    monkeypatch.setattr(settings, "UTR_REPORT_SESSION", SecretStr("test-provider-session"))
    monkeypatch.setattr(settings, "UTR_SESSION_KEY", SecretStr(Fernet.generate_key().decode()))


@pytest.mark.parametrize(("score", "message"), [
    ([(6, 5)], "5:5 后须领先两局"), ([(6, 4), (5, 6), (7, 5)], "5:5 后须领先两局"),
    ([(4, 3)], "3:3 后不能仅领先一局"), ([(6, 4), (3, 4), (7, 5)], "3:3 后不能仅领先一局"),
])
def test_utr_rejects_an_unfinished_set(score, message):
    with pytest.raises(ValueError, match=message):
        _score_payload("2026-12-02T07:00:00Z", "S", {"winner1": 100, "loser1": 200}, score, False, None)


@pytest.mark.parametrize("score", [(4, 0), (4, 1), (4, 2), (7, 5)])
def test_utr_allows_two_game_margin(score):
    payload = _score_payload("2026-12-02T07:00:00Z", "S", {"winner1": 100, "loser1": 200}, [score], False, None)
    assert (payload["winnerSet1"], payload["loserSet1"]) == tuple(map(str, score))


def test_reporting_recovers_a_new_receipt_with_a_changed_upstream_date(monkeypatch):
    from app.services.utr_website import _results

    payload = _score_payload("2026-12-02T07:00:00Z", "S", {"winner1": 100, "loser1": 200}, [(4, 2)], False, None)
    historical = {"id": 41, "teamType": "S", "sportTypeId": 1, "players": {"winner1": {"id": 100}, "loser1": {"id": 200}},
                  "score": {"1": {"winner": 4, "loser": 2}}, "date": "2026-11-30T09:00:00Z", "submittingMemberId": 500,
                  "winner1Status": "accepted", "loser1Status": None, "finalized": False, "isRejected": False}
    rows = [historical]
    events = []

    def submit(_client, score):
        assert score == payload
        events.append("post")
        rows.append(dict(historical, id=42, date="2026-12-02T12:18:22"))
        return {"body": {}}

    def request(_client, method, _origin, path, **_kwargs):
        assert method == "GET"
        response = Response()
        response.status_code = 200
        response._content = json.dumps(rows if path == _results.PENDING_RESULTS else []).encode()
        return response

    monkeypatch.setattr(UTR, "_require_cookie_session", lambda _: {"member_id": 500, "player_id": 100})
    monkeypatch.setattr(UTR, "_request", request)
    monkeypatch.setattr(UTR, "_submit_score", submit)
    with UTR() as client:
        baseline = client.existing_score_ids(payload, 100)
        assert baseline == [41]
        assert client.report_score(payload, existing_ids=baseline, player_id=100)["result_id"] == 42
        assert client.reconcile_score(payload, 42)["result_id"] == 42
        assert client.reconcile_score(payload) is None
        assert client.reconcile_score(payload, existing_ids=baseline)["result_id"] == 42
        rows.append(dict(historical, id=43, date="2026-12-02T12:18:24"))
        with pytest.raises(RuntimeError, match="多条匹配"):
            client.reconcile_score(payload, existing_ids=baseline)
    assert events == ["post"]


@pytest.mark.asyncio
async def test_certifying_an_existing_tournament_keeps_unbound_scores_local(db, enable_utr, monkeypatch):
    tid, owner = await event(db, 2, TournamentConfig(discipline="singles"))
    monkeypatch.setattr(get_settings(), "UTR_ALERT_USER_PUBLIC_ID", owner.public_id)
    registrations = {}
    for user_id in ("2", "3"):
        entry = await register(db, tid, user_id)
        registrations[user_id] = await db.get(TournamentRegistration, entry["registration_id"])
        assert registrations[user_id].utr_player_id is None
    db.add(UtrConnection(user_id="2", player_id="102", member_id="202", cookies=b"test"))
    (await db.get(Tournament, tid)).utr_certified = True
    await db.commit()

    await tournaments.close_registration(tid, owner, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="certified-after-registration", publish=True), owner, db)
    match, = (await tournaments.get_tournament(tid, owner, db))["matches"]
    result = ResultCommand(expected_version=1, winner_id=match["team_a_id"], score="4:2")
    assert await tournaments.record_result(tid, match["id"], result, owner, db) == {
        "msg": "ok", "utr_sync": "local_only",
    }
    await db.commit()
    saved_match, = (await tournaments.get_tournament(tid, owner, db))["matches"]
    assert saved_match["score"] == "4:2" and saved_match["status"] == "completed"
    assert await db.get(UtrScoreJob, match["id"]) is None
    assert registrations["2"].utr_player_id == "102"
    assert registrations["3"].utr_player_id is None
    alert = await db.scalar(select(Notification).where(
        Notification.ref_id == tid, Notification.ref_type == "utr_score",
    ))
    assert alert.user_id == owner.id

    db.add(UtrConnection(user_id="3", player_id="103", member_id="203", cookies=b"test"))
    await db.commit()
    result = result.model_copy(update={"reason": "补齐 UTR 绑定"})
    assert await tournaments.record_result(tid, match["id"], result, owner, db) == {
        "msg": "ok", "utr_sync": "draft",
    }
    await db.commit()
    job = await db.get(UtrScoreJob, match["id"])
    assert {player["user_id"]: player["player_id"] for player in job.participants.values()} == {
        "2": "102", "3": "103",
    }
    assert registrations["3"].utr_player_id == "103"
    assert job.status == "draft" and not await utr_scores.process_next(db)


@pytest.mark.asyncio
async def test_participant_reports_once_then_opponent_accepts_automatically(db, enable_utr, monkeypatch):
    from app.services.utr_website import _results

    tid, owner = await event(db, 2, TournamentConfig(discipline="singles"))
    (await db.get(Tournament, tid)).utr_certified = True
    for uid in (2, 3):
        db.add(UtrConnection(user_id=str(uid), player_id=str(uid + 100), member_id=str(uid + 200), cookies=str(uid).encode()))
        await db.flush()
        await register(db, tid, str(uid))
    await tournaments.close_registration(tid, owner, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="participant-report", publish=True), owner, db)
    match, = (await tournaments.get_tournament(tid, owner, db))["matches"]
    await tournaments.record_result(tid, match["id"], ResultCommand(expected_version=1, winner_id=match["team_a_id"], score="4:2"), owner, db)
    await db.commit()
    job = await db.get(UtrScoreJob, match["id"])
    assert job.status == "draft" and not await utr_scores.process_next(db)
    initial_token = utr_scores.draft_token(job)
    req = ResultCommand(expected_version=1, winner_id=match["team_a_id"], score="4:1", reason="纠正比分")
    await tournaments.record_result(tid, match["id"], req, owner, db)
    with pytest.raises(HTTPException, match="比分已变化"):
        await tournaments.submit_utr_result(tid, match["id"], UtrSubmitCommand(expected_version=1, draft_token=initial_token), owner, db)
    await tournaments.reset_result(tid, match["id"], req, owner, db)
    assert not await utr_scores.process_next(db)
    await tournaments.record_result(tid, match["id"], req.model_copy(update={"score":"4:2"}), owner, db)
    await db.flush()
    job = await db.get(UtrScoreJob, match["id"])
    submit = UtrSubmitCommand(expected_version=1, draft_token=utr_scores.draft_token(job))
    assert await tournaments.submit_utr_result(tid, match["id"], submit, owner, db) == {"utr_sync":"queued"}
    assert await tournaments.submit_utr_result(tid, match["id"], submit, owner, db) == {"utr_sync":"queued"}
    with pytest.raises(HTTPException, match="已开始"):
        await tournaments.reset_result(tid, match["id"], req, owner, db)
    await db.commit()
    winner = int(job.participants["winner1"]["player_id"])
    loser = int(job.participants["loser1"]["player_id"])
    post_calls = []
    rows = []

    def restore(cookies):
        client = UTR()
        client.test_player = 100 + int(cookies)
        return client

    def request(client, method, _origin, path, *, authenticated, payload=None):
        assert authenticated
        body = []
        if method == "POST":
            post_calls.append((path, client.test_player))
            if path.endswith("submit"):
                assert client.test_player == winner and set(payload) == set(job.payload) - {"_report"}
                rows.append({"id": 92, "teamType": "S", "sportTypeId": 1, "players": {"winner1": {"id": winner}, "loser1": {"id": loser}},
                             "date":"2026-12-02T12:18:22", "submittingMemberId": winner + 100,
                             "score":{"1":{"winner":4,"loser":2}}, "winner1Status":"accepted", "loser1Status":None,
                             "finalized":False,"isRejected":False})
                body = {}  # Simulate an acknowledgement without a usable receipt ID.
            else:
                assert path == "/v1/score/92/accept" and client.test_player == loser
                rows[0] = dict(rows[0], loser1Status="accepted", finalized=True)
                body = rows[0]
        elif path == _results.PENDING_RESULTS:
            body = rows
        response = Response()
        response.status_code = 200
        response._content = json.dumps(body).encode()
        return response

    monkeypatch.setattr(utr_accounts, "restore", restore)
    monkeypatch.setattr(UTR, "_require_cookie_session", lambda client: {"player_id":client.test_player, "member_id":client.test_player + 100})
    monkeypatch.setattr(UTR, "_request", request)
    assert await utr_scores.process_next(db)
    assert await utr_scores.process_next(db)
    assert not await utr_scores.process_next(db)
    assert job.status == "confirmed"
    assert job.result["result_id"] == 92
    assert post_calls == [("/v1/score/submit", winner), ("/v1/score/92/accept", loser)]


@pytest.mark.asyncio
async def test_certified_doubles_require_binding_and_confirm_each_player_once(db, enable_utr, monkeypatch):
    tid, organizer = await event(db, 4, TournamentConfig(discipline="doubles", pairing="random"))
    monkeypatch.setattr(get_settings(), "UTR_ALERT_USER_PUBLIC_ID", organizer.public_id)
    tournament = await db.get(Tournament, tid)
    tournament.utr_certified = True
    user = await db.get(User, "2")
    with pytest.raises(HTTPException, match="绑定"):
        await tournaments.register_tournament(tid, RegistrationCommand(), user, db)

    for uid in range(2, 6):
        identity = str(uid)
        connection = UtrConnection(user_id=identity, player_id=str(uid+100), member_id=str(uid+200),
                                   player_name=f"PLAYER {uid}", cookies=b"simulated",
                                   expires_at=utr_accounts.now()+timedelta(hours=-1 if uid == 2 else 1))
        db.add(connection)
        await db.flush()
        response = await register(db, tid, identity)
        participant = await db.get(TournamentRegistration, response["registration_id"])
        assert participant.utr_player_id == str(uid+100)
        assert participant.utr_authorized_at is None
        connection.expires_at = utr_accounts.now() + timedelta(hours=1)
    await tournaments.close_registration(tid, organizer, db)
    await draw_at_cutoff(tid, DrawCommand(idempotency_key="utr-doubles", expected_version=0), organizer, db)
    await tournaments.publish_draw(tid, VersionCommand(expected_version=1), organizer, db)
    match, = (await tournaments.get_tournament(tid, organizer, db))["matches"]
    req = ResultCommand(expected_version=1, winner_id=match["team_b_id"], score="4:6 6:7")
    assert (await tournaments.record_result(tid, match["id"], req, organizer, db))["utr_sync"] == "draft"
    await db.commit()

    app = FastAPI()
    app.include_router(users.router)
    app.dependency_overrides[get_db] = lambda: db
    lookups = []

    def lookup_name(_client, player_id):
        lookups.append(player_id)
        return f"PLAYER {player_id - 100}"

    monkeypatch.setattr(UTR, "get_public_player_name", lookup_name)
    path = "/users/me/utr-record/matches?mini_program_env=trial&page_size=1"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated") as client:
        assert (await client.get(path)).status_code == 401
        for own_side, other_side, outcome, score in (
            ("team_a_id", "team_b_id", "loss", "4:6 6:7"),
            ("team_b_id", "team_a_id", "win", "6:4 7:6"),
        ):
            players = (await db.scalars(select(TournamentTeamMember).where(TournamentTeamMember.team_id.in_(
                (match[own_side], match[other_side])
            )).order_by(TournamentTeamMember.id))).all()
            owner = next(player.user_id for player in players if player.team_id == match[own_side])
            opponent = next(player.user_id for player in players if player.team_id == match[other_side])
            if own_side == "team_a_id":
                for identity in (owner, opponent):
                    (await db.get(UtrConnection, identity)).player_name = None
                await db.commit()
            headers = {"Authorization": "Bearer " + create_access_token(owner)}
            response = await client.get(path, headers=headers)
            assert response.status_code == 200
            data = response.json()
            assert data["total"] == 1
            result, = data["items"]
            assert result["opponents"] == [f"PLAYER {player.user_id}" for player in players
                                            if player.team_id == match[other_side]]
            assert (result["outcome"], result["score"]) == (outcome, score)
            assert result["utr_result_id"] is None
            assert data["player_name"] == f"PLAYER {owner}"
            if own_side == "team_a_id":
                assert sorted(lookups) == sorted((int(owner) + 100, int(opponent) + 100))
                assert (await db.get(UtrConnection, opponent)).player_name == f"PLAYER {opponent}"
                lookups.clear()
            assert (await client.get(path + "&page=2", headers=headers)).json()["items"] == []
            assert not lookups
        headers = {"Authorization": "Bearer " + create_access_token(organizer.id)}
        assert (await client.get(path, headers=headers)).json()["items"] == []

    calls = []

    def score_snapshot(cookies, payload, player_id):
        assert cookies and int(player_id) == payload["winner1"]["id"]
        return [899]

    def deliver(previous, payload, saved, slot, cookies):
        calls.append((previous, slot))
        assert cookies
        assert payload["_report"]["existing"] == [899]
        assert (payload["winnerSet1"], payload["loserSet1"], payload["winnerSet2"], payload["loserSet2"]) == ("6", "4", "7", "6")
        assert "tiebreakerSet2" not in payload
        if previous == "queued":
            return None  # Lost receipt. The next operation can only reconcile.
        if previous == "report_unknown":
            return {
                "result_id":900, "statuses":dict.fromkeys(("winner1", "winner2", "loser1", "loser2")),
                "is_rejected":False, "finalized":False,
            }
        if previous == "confirming" and slot == "winner1":
            denied = Response()
            denied.status_code = 403
            raise UTRHTTPError("POST", "/test", denied)
        statuses = {**saved["statuses"], slot:"accepted"}
        return {**saved, "statuses":statuses, "finalized":all(statuses.values())}

    monkeypatch.setattr(utr_scores, "score_snapshot", score_snapshot)
    monkeypatch.setattr(utr_scores, "deliver", deliver)
    assert not await utr_scores.process_next(db)
    draft = await db.get(UtrScoreJob, match["id"])
    await tournaments.submit_utr_result(tid, match["id"], UtrSubmitCommand(expected_version=1, draft_token=utr_scores.draft_token(draft)), organizer, db)
    await db.commit()
    assert await utr_scores.process_next(db)
    job = await db.get(UtrScoreJob, match["id"])
    assert job.status == "report_unknown"
    assert not await utr_scores.process_next(db)
    with pytest.raises(HTTPException, match="已开始"):
        await tournaments.reset_result(tid, match["id"], req.model_copy(update={"reason":"改分"}), organizer, db)
    assert (await tournaments.retry_utr_result(tid, match["id"], organizer, db))["utr_sync"] == "report_unknown"
    await db.commit()
    assert await utr_scores.process_next(db)  # Read-only reconciliation of the missing report receipt.
    assert await utr_scores.process_next(db)  # The first confirmation is explicitly rejected.
    assert job.status == "confirm_refused"
    assert not await utr_scores.process_next(db)
    assert (await tournaments.retry_utr_result(tid, match["id"], organizer, db))["utr_sync"] == "confirm_retry"
    await db.commit()
    for _ in range(4):
        processed = await utr_scores.process_next(db)
        await db.refresh(job)
        assert processed, (job.status, job.working_slot, calls)
    assert job.status == "confirmed"
    assert calls == [("queued", None), ("report_unknown", None), ("confirming", "winner1"), ("confirm_retry", "winner1"),
                     ("confirming", "winner2"), ("confirming", "loser1"), ("confirming", "loser2")]
    assert not await utr_scores.process_next(db)
    detail = await tournaments.get_tournament(tid, organizer, db)
    assert detail["matches"][0]["utr_sync"] == {"status":"confirmed", "confirmed":4, "players":4}
    assert detail["matches"][0]["score"] == req.score
    player = await db.get(User, "2")
    history = await users.my_utr_matches(1, 10, player, db)
    assert history.items[0]["utr_result_id"] == "900"
    alerts = (await db.scalars(select(Notification).where(Notification.title.like("UTR %")))).all()
    assert len(alerts) == 2
    assert all(alert.user_id == organizer.id and alert.ref_id == tid for alert in alerts)


@pytest.mark.asyncio
async def test_refresh_failure_keeps_existing_record_and_alerts_once(db, enable_utr, monkeypatch):
    from app.api.v1 import users

    operator = await db.get(User, "1")
    operator.utr_rating = 3.17
    monkeypatch.setattr(get_settings(), "UTR_ALERT_USER_PUBLIC_ID", operator.public_id)

    async def rate_limit(*args):
        return None

    def invalid_cookie(*args):
        raise RuntimeError("private upstream data")

    monkeypatch.setattr(users, "check_rate_limit", rate_limit)
    monkeypatch.setattr(utr_accounts, "restore", invalid_cookie)
    db.add(UtrConnection(user_id=operator.id, player_id="123", member_id="456", cookies=b"mock"))
    await db.commit()
    for _ in range(2):
        record = await users.refresh_my_utr_record(operator, db)
        assert record.refresh_deferred and float(record.rating) == 3.17
        await db.commit()
    alert, = (await db.scalars(select(Notification).where(Notification.title.like("UTR %")))).all()
    assert alert.user_id == operator.id and "RuntimeError" in alert.content
    assert "private upstream data" not in alert.content


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["1", "2"])
async def test_existing_utr_login_requires_a_session_for_admins_and_players(db, enable_utr, monkeypatch, user_id):
    class LoginResponse(Response):
        def __init__(self, status_code, body):
            super().__init__()
            self.status_code = status_code
            self._content = json.dumps(body).encode()

    member = {"id": 456, "email": "player@example.com",
              "claimedPlayer": {"playerId": 123, "firstName": "Xiaoming", "lastName": "Li"}}
    cookie_value = "upstream-session-must-not-be-returned"

    def login_request(client, method, _origin, path, *, authenticated, payload):
        assert (method, path, authenticated) == ("POST", "/api/v1/auth/login", False)
        attempt = payload["password"]
        if attempt == "wrong-password":
            return LoginResponse(401, {"message": "untrusted upstream response"})
        if attempt == "mfa-required":
            return LoginResponse(200, {"mfaToken": "private-mfa-token"})
        if attempt == "valid-session":
            client._session.cookies.set_cookie(create_cookie("jwt", cookie_value, domain=".utrsports.net", secure=True))
        return LoginResponse(200, {"member": member})

    async def no_rate_limit(*args):
        pass

    monkeypatch.setattr(UTR, "_request", login_request)
    monkeypatch.setattr(utr, "check_rate_limit", no_rate_limit)
    app = FastAPI()
    app.include_router(utr.router)
    app.dependency_overrides[get_db] = lambda: db
    headers = {"Authorization": "Bearer " + create_access_token(user_id)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated", headers=headers) as client:
        assert (await client.get("/utr/status")).json()["bound"] is False
        for consent in ({}, {"remember_login": False}):
            response = await client.post("/utr/login", json={"email": member["email"], "password": "valid-session", **consent})
            assert response.status_code == 422 and "自动续期" in response.json()["detail"]
            assert await db.get(UtrConnection, user_id) is None
        for password, reason in [("wrong-password", "UTR 密码可能不正确。请重新输入密码，或到 UTR 官网使用「忘记密码」重置后再绑定。"), ("mfa-required", "额外的安全验证"),
                                 ("missing-session", "未返回有效登录会话")]:
            response = await client.post("/utr/login", json={"email": member["email"], "password": password, "remember_login": True})
            assert response.status_code == 409 and reason in response.json()["detail"]
            assert all(value not in response.text for value in (password, "private-mfa-token", "untrusted upstream response"))
            assert await db.get(UtrConnection, user_id) is None

        response = await client.post("/utr/login", json={
            "email": member["email"], "password": "valid-session", "remember_login": True,
        })
        assert response.json() == {"state": "complete", "bound": True, "player_id": "123"}
        connection = await db.get(UtrConnection, user_id)
        assert connection is not None and cookie_value.encode() not in connection.cookies
        assert connection.player_name == "XIAOMING LI"
        assert cookie_value not in response.text and "valid-session" not in response.text
        assert connection.login_credentials and b"valid-session" not in connection.login_credentials

        connection.expires_at = utr_accounts.now() - timedelta(minutes=1)
        await db.flush()
        renewed = await utr_scores.player_connection(db, user_id, "123")
        assert renewed is connection and utr_accounts.ready(connection)

        connection.expires_at = utr_accounts.now() - timedelta(minutes=1)
        connection.login_credentials = utr_accounts.encrypt_login(member["email"], "wrong-password")
        await db.flush()
        assert await utr_scores.player_connection(db, user_id, "123") is None
        assert connection.login_credentials is None and connection.player_id == "123"


@pytest.mark.asyncio
async def test_email_signup_explains_password_errors_before_requesting_utr(db, enable_utr, monkeypatch):
    requests = []

    def reject_signup(_client, method, _origin, path, *, authenticated, payload):
        assert method == "POST" and not authenticated
        requests.append((path, payload["password"]))
        response = Response()
        response.status_code = 401 if path == "/api/v1/auth/login" else 422
        response._content = b'{"message":"private upstream detail"}'
        return response

    async def no_rate_limit(*args):
        pass

    monkeypatch.setattr(UTR, "_request", reject_signup)
    monkeypatch.setattr(utr, "check_rate_limit", no_rate_limit)
    app = FastAPI()
    app.include_router(utr.router)
    app.dependency_overrides[get_db] = lambda: db
    headers = {"Authorization": "Bearer " + create_access_token("2")}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated", headers=headers) as client:
        path = "/utr/registration"
        body = {"email": "signup@example.com", "remember_login": True}
        missing_consent = await client.post(path, json={"email": body["email"], "password": "Abcdefg1"})
        assert missing_consent.status_code == 422 and "自动续期" in missing_consent.json()["detail"]
        bad_email = await client.post(path, json={**body, "email": "bad address", "password": "Abcdefg1"})
        assert bad_email.status_code == 422 and "注册邮箱" in bad_email.json()["detail"]
        for password in ("lowercase1", "UPPERCASE1", "NoNumbers", "Abcdef1", "Abcdefg1\n"):
            rejected = await client.post(path, json={**body, "password": password})
            assert rejected.status_code == 422
            assert "大写字母" in rejected.json()["detail"] and "问卷" not in rejected.text
            assert password not in rejected.text
        assert requests == []

        for password in ("Abcdefg1", "Abcdefg1!"):
            rejected = await client.post(path, json={**body, "password": password})
            assert rejected.status_code == 422 and "核对邮箱和密码" in rejected.json()["detail"]
            assert "private upstream detail" not in rejected.text
        assert requests == [(path, password) for password in ("Abcdefg1", "Abcdefg1!")
                            for path in ("/api/v1/account/register", "/api/v1/auth/login")]
        assert await db.get(UtrSignup, "2") is None


@pytest.mark.asyncio
async def test_existing_email_registration_resumes_pending_utr_verification(db, enable_utr, monkeypatch):
    async def no_rate_limit(*args):
        pass

    calls = []

    def rejected_registration(_client):
        calls.append("register")
        response = Response()
        response.status_code = 422
        raise UTRHTTPError("POST", "/api/v1/account/register", response)

    def sign_in(_client, *, force):
        assert force
        calls.append("login")
        return {"member_id": 456, "player_id": None}

    def pending_status(_client):
        calls.append("status")
        return {"state": "email_verification_required", "member_id": 456, "player_id": None}

    monkeypatch.setattr(UTR, "register_email", rejected_registration)
    monkeypatch.setattr(UTR, "login", sign_in)
    monkeypatch.setattr(UTR, "get_registration_status", pending_status)
    monkeypatch.setattr(utr, "check_rate_limit", no_rate_limit)
    app = FastAPI()
    app.include_router(utr.router)
    app.dependency_overrides[get_db] = lambda: db
    headers = {"Authorization": "Bearer " + create_access_token("2")}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated", headers=headers) as client:
        response = await client.post("/utr/registration", json={"email": "existing@example.com", "password": "Abcdefg1", "remember_login": True})
        assert response.status_code == 200
        assert response.json()["state"] == "email_verification_required"
        assert response.json()["resumed_existing"] is True
        assert "member_id" not in response.json()
    assert await db.get(UtrSignup, "2") is not None
    assert await db.get(UtrConnection, "2") is None
    assert calls == ["register", "login", "status"]


@pytest.mark.asyncio
async def test_utr_login_restarts_player_onboarding_without_local_signup(db, enable_utr, monkeypatch):
    async def no_rate_limit(*args):
        pass

    def login(_client, *, force):
        assert force
        return {"member_id": 456, "player_id": None}

    def account(client):
        client._account = {"member_id": 456, "player_id": None}
        return {"emailVerificationRequired": False, "emailConfirmed": True, "onboardingCompleted": False}

    def upstream(_client, method, _origin, path, *, authenticated):
        assert (method, path, authenticated) == ("GET", "/v2/onboarding", True)
        response = Response()
        response.status_code = 200
        response._content = b'{"nextStep":{"name":"create-player"}}'
        return response

    monkeypatch.setattr(utr, "check_rate_limit", no_rate_limit)
    monkeypatch.setattr(UTR, "login", login)
    monkeypatch.setattr(UTR, "_registration_account", account)
    monkeypatch.setattr(UTR, "_registration_request", upstream)
    app = FastAPI()
    app.include_router(utr.router)
    app.dependency_overrides[get_db] = lambda: db
    headers = {"Authorization": "Bearer " + create_access_token("2")}
    assert await db.get(UtrSignup, "2") is None
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated", headers=headers) as client:
        result = await client.post("/utr/login", json={"email": "existing@example.com", "password": "Abcdefg1", "remember_login": True})
        assert result.status_code == 200, result.text
        assert result.json()["state"] == "onboarding"
        assert result.json()["next_step"] == "create-player" and not result.json()["bound"]
    assert await db.get(UtrSignup, "2") is not None
    assert await db.get(UtrConnection, "2") is None


def test_unconfirmed_email_without_available_code_can_retry(monkeypatch):
    monkeypatch.setattr(UTR, "_registration_account", lambda _: {
        "emailVerificationRequired": False, "emailConfirmed": False, "onboardingCompleted": False,
    })
    with UTR() as client:
        client._account = {"member_id": 456, "player_id": None}
        assert client.get_registration_status()["state"] == "email_verification_required"
        client._account = None
        reply = client.send_registration_code()
        assert reply["outcome"] == "verification_not_ready" and not reply["sent"]
        assert reply["resend_in_seconds"] is None
        assert client.verify_registration_code("123456")["outcome"] == "verification_not_ready"


@pytest.mark.parametrize("ready_after, outcome", [(4, "sent"), (12, "verification_wait_timeout")])
def test_wait_for_email_code_retries_only_until_ready_or_timeout(monkeypatch, ready_after, outcome):
    from types import SimpleNamespace

    now = 0
    attempts = []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def send(_client):
        attempts.append(now)
        return {"outcome": "sent" if now >= ready_after else "verification_not_ready"}

    monkeypatch.setattr(utr, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    assert utr._wait_for_code(None, send)["outcome"] == outcome
    assert attempts == list(range(0, min(ready_after + 2, 10), 2))


@pytest.mark.asyncio
async def test_utr_code_already_sent_does_not_require_a_local_validation_timer(db, enable_utr, monkeypatch):
    upstream_calls = []

    def registration_account(client):
        client._account = {"member_id": 456, "player_id": None}
        return {"emailVerificationRequired": True, "emailConfirmed": False}

    def code_request(_client, method, _origin, path, *, authenticated, payload):
        assert method == "POST" and not authenticated
        upstream_calls.append((path.rsplit("/", 1)[-1], payload))
        if path.endswith("/send"):
            outcome = "alreadySent"
        else:
            outcome = "expired" if payload["code"] == "012300" else "verified"
        response = Response()
        response.status_code = 200
        response._content = json.dumps({"outcome": outcome}).encode()
        return response

    async def no_rate_limit(*args):
        pass

    monkeypatch.setattr(UTR, "_registration_account", registration_account)
    monkeypatch.setattr(UTR, "_request", code_request)
    monkeypatch.setattr(utr, "check_rate_limit", no_rate_limit)
    signup = UtrSignup(user_id="2", expires_at=utr_accounts.now() + timedelta(hours=1))
    with UTR(email="fixture@example.com") as utr_client:
        utr_accounts.save_signup(signup, utr_client, "fixture@example.com")
    db.add(signup)
    await db.commit()

    app = FastAPI()
    app.include_router(utr.router)
    app.dependency_overrides[get_db] = lambda: db
    headers = {"Authorization": "Bearer " + create_access_token("2")}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated", headers=headers) as client:
        legacy_progress = await client.get("/utr/registration")
        assert legacy_progress.json() == {"state": "existing_account", "bound": False}
        sent = (await client.post("/utr/registration/code")).json()
        assert sent["outcome"] == "alreadySent" and sent["code_remaining_seconds"] == 0
        assert 0 < sent["resend_in_seconds"] <= 60
        blocked = (await client.post("/utr/registration/code")).json()
        assert blocked["outcome"] == "tooSoon"
        expired = (await client.post("/utr/registration/verify", json={"code": "012300"})).json()
        assert expired["outcome"] == "expired" and not expired["verified"]
        checked = (await client.post("/utr/registration/verify", json={"code": "012345"})).json()
        assert checked["verified"]
        assert upstream_calls == [("send", {"trigger": "initial"}),
                                  ("verify", {"code": "012300"}), ("verify", {"code": "012345"})]


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_session", [False, True])
async def test_registration_cooldown_survives_request_boundaries(db, enable_utr, monkeypatch, stale_session):
    calls = []

    class FakeClient:
        player_name = None
        def __init__(self, email=None, password=None, cookies=None, **kwargs):
            self.email = email
            self.password = password
            self.cookies = cookies
            self.clock = (0, 0)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

        def close(self):
            pass

        def register_email(self):
            return {"state":"email_verification_required"}

        def export_cookies(self):
            if "login" in calls:
                return b"updated-session"
            return b"mock-cookie-contents"

        def session_status(self):
            return {"expires_at": None}

        def complete_registration(self, *, profile, survey, player_action, player_id):
            assert profile["birthday"].isoformat() == "1990-07-10"
            assert (profile["first_name"], profile["last_name"], profile["location"]) == ("XIAOMING", "OUYANG", "SHANGHAI")
            assert (profile["phone"], profile["phone_country"]) == ("+8613800000000", "CN")
            assert "region" not in profile
            assert survey == {"age_started":14,"frequency":2,"matches_count":3,"levels":["4"]}
            assert player_action == "claim" and player_id == 38011
            return {"state":"complete", "player_id":38011, "member_id":38012}

        def restore_code_window(self, code, cooldown, _):
            self.clock = (code, cooldown)

        def send_registration_code(self):
            if stale_session and self.cookies == b"mock-cookie-contents":
                return {"sent":False, "outcome":"verification_not_ready"}
            calls.append("email-sent")
            return {"sent":True, "outcome":"sent", "resend_in_seconds":65}

        def login(self, *, force):
            assert force and self.email == "tester@example.com" and self.password == "FakePassword42"
            calls.append("login")

        def resend_registration_code(self):
            if self.clock[1]:
                return {"sent":False, "outcome":"tooSoon", "resend_in_seconds":self.clock[1]}
            return self.send_registration_code()

        def verify_registration_code(self, code):
            assert code == "012345"
            assert self.clock[0] > 0
            return {"verified":True, "outcome":"verified"}

    async def no_rate_limit(*args):
        pass

    monkeypatch.setattr(utr, "UTR", FakeClient)
    monkeypatch.setattr(utr_accounts, "UTR", FakeClient)
    monkeypatch.setattr(utr, "check_rate_limit", no_rate_limit)
    app = FastAPI()
    app.include_router(utr.router)

    async def use_test_db():
        try:
            yield db
            await db.commit()
        except Exception:
            await db.rollback()
            raise

    app.dependency_overrides[get_db] = use_test_db
    headers = {"Authorization":"Bearer "+create_access_token("2")}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated", headers=headers) as client:
        invalid = await client.post("/utr/registration", json={"password":"must-not-echo"})
        assert invalid.status_code == 422
        assert "must-not-echo" not in invalid.text
        response = await client.post("/utr/registration", json={
            "email":"tester@example.com", "password":"FakePassword42", "remember_login": True,
        })
        assert response.json()["state"] == "email_verification_required"
        row = await db.scalar(select(UtrSignup))
        assert b"tester@example.com" not in row.session and b"mock-cookie-contents" not in row.session
        assert row.login_credentials and b"FakePassword42" not in row.login_credentials
        encrypted_login = row.login_credentials
        sent = (await client.post("/utr/registration/code")).json()
        assert sent["sent"] and 0 < sent["code_remaining_seconds"] <= 60
        denied = (await client.post("/utr/registration/code")).json()
        assert denied["outcome"] == "tooSoon" and calls == (["login"] if stale_session else []) + ["email-sent"]
        checked = (await client.post("/utr/registration/verify", json={"code":"012345"})).json()
        assert checked["verified"] and checked["code_remaining_seconds"] == 0
        region = ["上海市", "市辖区"]
        formatted = await client.post("/utr/registration/format", json={
            "first_name":"小明","last_name":"欧阳","region":region,
        })
        assert formatted.json() == {"first_name":"XIAOMING","last_name":"OUYANG","location":"SHANGHAI"}
        submit = {
            "profile":{"first_name":"小明","last_name":"欧阳","location":"BEIJING","region":region,
                       "phone":"13800000000","gender":"F","birthday":"1990-07-10"},
            "survey":{"age_started":14,"frequency":2,"matches_count":3,"levels":["4"]},
            "player_action":"claim","player_id":"38011",
        }
        assert (await client.post("/utr/registration/complete", json=submit)).status_code == 422
        submit["profile"]["location"] = formatted.json()["location"]
        completed = await client.post("/utr/registration/complete", json=submit)
        assert completed.json() == {"state":"complete", "bound":True, "player_id":"38011"}
        connection = await db.get(UtrConnection, "2")
        assert connection.player_id == "38011" and connection.member_id == "38012"
        assert b"mock-cookie-contents" not in connection.cookies
        assert connection.login_credentials == encrypted_login
        assert await db.get(UtrSignup, "2") is None

def test_utr_name_and_region_normalization():
    assert normalize_name("单", surname=True) == "SHAN"
    assert normalize_name("Anne-Marie") == "ANNE-MARIE"
    assert normalize_region(["陕西省", "西安市"]) == "XI'AN"
    assert normalize_region(["香港特别行政区", "香港岛", "中西区"]) == "HONG KONG"
    assert normalize_region(["河南省", "省直辖县级行政区划", "济源市"]) == "JIYUAN"
    assert normalize_region(["福建省", "厦门市"]) == "XIAMEN"
    with pytest.raises(ValueError, match="具体城市"):
        normalize_region(["河南省", "省直辖县级行政区划"])
    with pytest.raises(ValueError, match="核对姓名"):
        normalize_name("李123")
