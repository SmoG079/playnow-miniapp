"""PlayNow-owned storage and request handling for authorized UTR sessions."""
import asyncio
import base64
import json
import time
from datetime import datetime, timedelta

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.core.config import get_settings
from app.models.models import User, UtrConnection, UtrSignup
from app.services.utr_website.client import UTR, UTRAuthError, UTRHTTPError, UTRError


def now():
    return datetime.utcnow()


def cipher():
    try:
        return Fernet(get_settings().UTR_SESSION_KEY.get_secret_value().encode())
    except ValueError:
        raise HTTPException(503, "UTR 接入尚未开放") from None


def available():
    settings = get_settings()
    if not settings.UTR_ENABLED:
        return False
    try:
        cipher()
    except HTTPException:
        return False
    return True


def enabled():
    if not get_settings().UTR_ENABLED:
        raise HTTPException(503, "UTR 接入尚未开放")
    return cipher()


async def upstream(client, operation):
    def execute():
        with client:
            return operation(client)

    try:
        return await run_in_threadpool(execute)
    except UTRHTTPError as exc:
        if exc.status_code == 429:
            retry = exc.retry_after
            headers = {"Retry-After": retry} if retry and retry.isdecimal() else {}
            raise HTTPException(429, "UTR 操作频繁，请稍后再试", headers=headers) from None
        if exc.status_code in (401, 403):
            raise HTTPException(409, "UTR 未授权此操作，请检查账号或前往 UTR 继续") from None
        if exc.status_code in (400, 409, 422):
            raise HTTPException(422, "UTR 未接受提交，请检查资料或使用已有账号登录") from None
        raise HTTPException(502, "UTR 暂时无法处理请求，请先检查当前进度") from None
    except UTRAuthError:
        raise HTTPException(409, "请重新登录 UTR，或在 UTR 官网完成账号验证") from None
    except UTRError:
        raise HTTPException(502, "无法核实 UTR 操作结果，请先检查当前进度") from None
    except (ValueError, KeyError, TypeError):
        raise HTTPException(422, "请核对 UTR 资料、问卷选项和档案信息") from None


def restore(ciphertext):
    try:
        return UTR(cookies=cipher().decrypt(ciphertext))
    except (InvalidToken, ValueError):
        raise HTTPException(409, "UTR 会话已失效，请重新登录") from None


def profile_expiry(client):
    deadline = client.session_status()["expires_at"]
    return datetime.fromisoformat(deadline).replace(tzinfo=None) if deadline else None


def ready(connection):
    return bool(connection and (not connection.expires_at or connection.expires_at > now()))


def encrypt_login(email: str, password: str) -> bytes:
    return cipher().encrypt(json.dumps({"email": email, "password": password}).encode())


def restore_signup_login(credentials: bytes, email: str) -> UTR:
    try:
        secret = json.loads(cipher().decrypt(credentials))
        if secret["email"].casefold() != email.casefold() or not secret["password"]:
            raise ValueError("注册凭据不匹配")
        return UTR(email=email, password=secret["password"], timeout=5)
    except (InvalidToken, KeyError, ValueError, TypeError, AttributeError):
        raise HTTPException(409, "注册会话无法恢复，请使用原 UTR 邮箱重新登录") from None


async def renew_connection(connection) -> bool:
    """Renew a locked binding and verify the login still owns the same profile."""
    if not connection or not connection.login_credentials:
        return False
    clock = now()
    if connection.login_retry_at and connection.login_retry_at > clock:
        return False

    def login():
        secret = json.loads(cipher().decrypt(connection.login_credentials))
        with UTR(email=secret["email"], password=secret["password"], timeout=10) as client:
            identity = client.login(force=True)
            if (str(identity["player_id"]), str(identity["member_id"])) != (connection.player_id, connection.member_id):
                raise UTRAuthError("UTR 账号与绑定档案不一致")
            return cipher().encrypt(client.export_cookies()), profile_expiry(client)

    try:
        connection.cookies, connection.expires_at = await run_in_threadpool(login)
    except UTRHTTPError as exc:
        if exc.status_code in (400, 401, 403, 422):
            connection.login_credentials = None
        else:
            retry = exc.retry_after or ""
            delay = int(retry) if retry.isdecimal() and len(retry) <= 6 else 0
            connection.login_retry_at = now() + timedelta(seconds=max(300, delay))
        return False
    except UTRAuthError:
        connection.login_credentials = None
        return False
    except (HTTPException, InvalidToken, UTRError, KeyError, ValueError, TypeError):
        connection.login_retry_at = now() + timedelta(minutes=5)
        return False
    connection.login_retry_at = None
    return True


async def lock_user(db, user_id):
    await db.get(User, user_id, with_for_update=True)


async def bind(db, user_id, identity, client, login_credentials: bytes):
    player = identity.get("player_id")
    member = identity.get("member_id")
    if (type(player) is not int or type(member) is not int
            or not 0 < player < 10**20 or not 0 < member < 10**20):
        raise HTTPException(409, "请先完成 UTR 球员档案的创建或认领")
    connection = await db.get(UtrConnection, user_id, with_for_update=True)
    if connection and (connection.player_id != str(player) or connection.member_id != str(member)):
        raise HTTPException(409, "请登录原先绑定的 UTR 账号")
    if connection is None:
        connection = UtrConnection(user_id=user_id, member_id=str(member), player_id=str(player))
        db.add(connection)
    connection.cookies = cipher().encrypt(client.export_cookies())
    connection.expires_at = profile_expiry(client)
    connection.login_credentials = login_credentials
    connection.login_retry_at = None
    if client.player_name:
        connection.player_name = client.player_name
    try:
        await db.flush()
    except IntegrityError:
        raise HTTPException(409, "这个 UTR 档案已绑定其他 PlayNow 用户") from None
    pending = await db.get(UtrSignup, user_id)
    if pending:
        await db.delete(pending)
    return {"state": "complete", "bound": True, "player_id": str(player)}


async def fill_player_names(db, missing: dict[str, str]) -> dict[str, str]:
    """Fetch only missing public names, without using a participant's session."""
    if not missing:
        return {}
    slots = asyncio.Semaphore(6)
    names: dict[str, str] = {}

    def fetch(player_id):
        with UTR(timeout=2.5) as client:
            return client.get_public_player_name(int(player_id))

    async def read(user_id, player_id):
        async with slots:
            try:
                name = await run_in_threadpool(fetch, player_id)
            except (UTRError, ValueError):
                return
            if name:
                names[user_id] = name

    try:
        async with asyncio.timeout(6):
            await asyncio.gather(*(read(user_id, player_id) for user_id, player_id in missing.items()))
    except TimeoutError:
        pass
    for user_id, name in sorted(names.items()):
        await db.execute(update(UtrConnection).where(
            UtrConnection.user_id == user_id,
            UtrConnection.player_id == missing[user_id],
            UtrConnection.player_name.is_(None),
        ).values(player_name=name))
    return names


def remaining(deadline):
    if deadline is None:
        return 0
    return max(0, int((deadline - now()).total_seconds() + 0.999))


def save_signup(row, client, email, outcome=None):
    row.session = cipher().encrypt(json.dumps({
        "email": email,
        "cookies": base64.b64encode(client.export_cookies()).decode(),
    }).encode())
    if outcome:
        if outcome.get("sent"):
            row.code_expires_at = now() + timedelta(seconds=60)
        if outcome.get("verified") or outcome.get("outcome") in ("expired", "client_expired"):
            row.code_expires_at = None
        wait = outcome.get("resend_in_seconds") or outcome.get("retry_after_seconds")
        if outcome.get("outcome") == "outcome_unknown":
            wait = max(wait or 0, 60)
        if wait:
            row.resend_at = max(row.resend_at or now(), now() + timedelta(seconds=wait))


def signup_status(status, row):
    return {**{k: v for k, v in status.items() if k not in ("member_id", "player_id")},
            "bound": False, "code_remaining_seconds": remaining(row.code_expires_at),
            "resend_in_seconds": remaining(row.resend_at)}


async def pending_client(db, user_id, *, timeout=15):
    await lock_user(db, user_id)
    signup = await db.get(UtrSignup, user_id, with_for_update=True)
    if not signup or signup.expires_at <= now():
        raise HTTPException(409, "注册会话已过期，请使用原 UTR 邮箱重新登录")
    try:
        payload = json.loads(cipher().decrypt(signup.session))
        client = UTR(email=payload["email"], cookies=base64.b64decode(payload["cookies"]), timeout=timeout)
    except (InvalidToken, ValueError, KeyError):
        raise HTTPException(409, "注册会话已失效，请重新登录") from None
    code_seconds = remaining(signup.code_expires_at)
    cooldown = remaining(signup.resend_at)
    clock = time.monotonic()
    client.restore_code_window(code_seconds, cooldown, clock)
    return signup, client, payload["email"]
