from datetime import date, timedelta
import re
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field, SecretStr, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.database import get_db
from app.core.rate_limit import check_rate_limit
from app.models.models import User, UtrConnection, UtrSignup
from app.services import utr_accounts as accounts
from app.services.utr_profile import normalize_name, normalize_region
from app.services.utr_website._registration import UTRRegistrationInputError
from app.services.utr_website.client import UTR, UTRAuthError, UTRError, UTRHTTPError, UTRLoginError


class PrivateInputRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def private_handler(request):
            try:
                return await handler(request)
            except RequestValidationError as exc:
                if self.name == "register":
                    fields = {error["loc"][-1] for error in exc.errors() if error["loc"]}
                    if "email" in fields:
                        raise HTTPException(422, "请输入有效的注册邮箱地址。") from None
                    if "password" in fields:
                        raise HTTPException(422, "请输入符合要求的 UTR 注册密码。") from None
                    raise HTTPException(422, "请检查注册邮箱和密码。") from None
                raise HTTPException(422, "请检查填写的 UTR 信息") from None

        return private_handler


router = APIRouter(prefix="/utr", tags=["utr"], route_class=PrivateInputRoute)


class Credentials(BaseModel):
    email: str = Field(min_length=3, max_length=100, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
    password: SecretStr = Field(min_length=1, max_length=100)
    remember_login: StrictBool = False


class Code(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$")


Region = Annotated[list[Annotated[str, Field(max_length=32)]], Field(min_length=2, max_length=3)]


class ProfileText(BaseModel):
    first_name: str | None = Field(None, min_length=1, max_length=50)
    last_name: str | None = Field(None, min_length=1, max_length=50)
    region: Region | None = None


class Profile(BaseModel):
    first_name: str = Field(min_length=1, max_length=50)
    last_name: str = Field(min_length=1, max_length=50)
    region: Region
    location: str = Field(min_length=1, max_length=200)
    phone: str = Field(min_length=4, max_length=24)
    gender: Literal["M", "F"]
    birthday: date


class Survey(BaseModel):
    age_started: int = Field(ge=2, le=100)
    frequency: int
    matches_count: int
    levels: list[str] = Field(min_length=1)


class Onboarding(BaseModel):
    profile: Profile
    survey: Survey
    player_action: Literal["create", "claim"] | None = None
    player_id: str | None = Field(None, pattern=r"^[1-9][0-9]{0,19}$")


async def limit(user_id, operation, count):
    accounts.enabled()
    await check_rate_limit(f"utr:{operation}:{user_id}", count, 60)


@router.get("/status")
async def status(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    connection = await db.get(UtrConnection, user.id)
    signup = await db.get(UtrSignup, user.id)
    return {"enabled": accounts.available(), "bound": connection is not None,
            "session_ready": accounts.ready(connection), "player_id": connection.player_id if connection else None,
            "signup_pending": bool(signup and signup.expires_at > accounts.now())}


async def start(req, user, db, *, create):
    if not req.remember_login:
        raise HTTPException(422, "请在新版小程序中同意连接 UTR 账号和自动续期，再继续。")
    await limit(user.id, "account", 4)
    await accounts.lock_user(db, user.id)
    if create:
        if await db.get(UtrConnection, user.id):
            raise HTTPException(409, "此用户已绑定 UTR，请重新登录原账号")
        pending = await db.get(UtrSignup, user.id)
        if pending and pending.expires_at > accounts.now():
            raise HTTPException(409, "已有注册流程，请继续注册或使用原邮箱登录")
    client = UTR(email=req.email, password=req.password.get_secret_value())

    def start_account(utr):
        recovering_existing = False
        if create:
            try:
                result = utr.register_email()
                if result["state"] != "sign_in_required":
                    return result
            except UTRRegistrationInputError as exc:
                raise HTTPException(422, str(exc)) from None
            except UTRHTTPError as exc:
                if exc.status_code in (400, 409, 422):
                    recovering_existing = True
                elif exc.status_code in (401, 403):
                    raise HTTPException(409, "UTR 未允许本次注册，请在 UTR 官网核对账号状态或完成安全验证。") from None
                elif exc.status_code == 429:
                    raise
                else:
                    raise HTTPException(502, "UTR 暂未确认注册结果，请先检查邮箱或在官网核对账号状态。") from None
            except UTRAuthError:
                raise HTTPException(409, "UTR 未建立有效的注册会话，请在官网核对账号状态。") from None
            except (UTRError, ValueError, KeyError, TypeError):
                raise HTTPException(502, "UTR 暂未确认注册结果，请先检查邮箱或在官网核对账号状态。") from None
        try:
            identity = utr.login(force=True)
        except UTRLoginError as exc:
            raise HTTPException(409, str(exc)) from None
        except UTRHTTPError as exc:
            if exc.status_code in (400, 401, 422):
                if recovering_existing:
                    raise HTTPException(422, "UTR 未接受注册，也未能恢复账号。请核对邮箱和密码，或到 UTR 官网检查账号状态。") from None
                if exc.status_code == 401 and not create:
                    raise HTTPException(409, "UTR 密码可能不正确。请重新输入密码，或到 UTR 官网使用「忘记密码」重置后再绑定。") from None
                raise HTTPException(409, "UTR 未接受登录，请核对邮箱和密码，并确认账号已激活。") from None
            if exc.status_code == 403:
                raise HTTPException(409, "UTR 拒绝本次登录，请登录 UTR 官网检查账号状态或完成安全验证。") from None
            if exc.status_code >= 500:
                raise HTTPException(502, "UTR 登录服务暂时不可用，请稍后重试。") from None
            raise
        if identity.get("player_id"):
            if recovering_existing:
                raise HTTPException(409, "该邮箱已有 UTR 账号，请选择「已有账号，登录绑定」。")
            return {**identity, "state": "complete"}
        try:
            progress = utr.get_registration_status()
            if recovering_existing:
                if progress["state"] == "complete":
                    raise HTTPException(409, "该邮箱已有 UTR 账号，请选择「已有账号，登录绑定」。")
                progress["resumed_existing"] = True
            return progress
        except (ValueError, KeyError, TypeError):
            raise HTTPException(502, "暂时无法确认 UTR 账号的邮箱验证进度，请稍后重试。") from None

    state = await accounts.upstream(client, start_account)
    if state.get("resumed_existing") and state["state"] == "onboarding":
        return {"state": "existing_account", "bound": False}
    credentials = accounts.encrypt_login(req.email, req.password.get_secret_value())
    if state["state"] == "complete" and state.get("player_id"):
        return await accounts.bind(db, user.id, state, client, credentials)
    pending = await db.get(UtrSignup, user.id, with_for_update=True)
    if pending is None:
        pending = UtrSignup(user_id=user.id)
        db.add(pending)
    pending.expires_at = accounts.now() + timedelta(hours=1)
    pending.code_expires_at = pending.resend_at = None
    pending.login_credentials = credentials
    accounts.save_signup(pending, client, req.email)
    return accounts.signup_status(state, pending)


@router.post("/login")
async def login(req: Credentials, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await start(req, user, db, create=False)


@router.post("/registration")
async def register(req: Credentials, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await start(req, user, db, create=True)


@router.get("/registration")
async def registration_status(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await limit(user.id, "status", 8)
    signup, client, email = await accounts.pending_client(db, user.id)
    if not signup.login_credentials:
        client.close()
        return {"state": "existing_account", "bound": False}
    state = await accounts.upstream(client, lambda utr: utr.get_registration_status())
    if state["state"] == "complete" and state.get("player_id"):
        return await accounts.bind(db, user.id, state, client, signup.login_credentials)
    accounts.save_signup(signup, client, email)
    return accounts.signup_status(state, signup)


@router.post("/registration/code")
async def send_code(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await limit(user.id, "send", 3)
    signup, client, email = await accounts.pending_client(db, user.id, timeout=5)
    if accounts.remaining(signup.resend_at):
        client.close()
        return accounts.signup_status({"outcome": "tooSoon", "sent": False}, signup)
    send = UTR.resend_registration_code if signup.resend_at else UTR.send_registration_code
    if not signup.login_credentials:
        result = await accounts.upstream(client, lambda utr: _wait_for_code(utr, send))
    else:
        try:
            result = await accounts.upstream(client, send)
        except HTTPException as exc:
            if not isinstance(exc.__context__, UTRAuthError):
                raise
            result = {"outcome": "verification_not_ready"}
        if result["outcome"] == "verification_not_ready":
            client = accounts.restore_signup_login(signup.login_credentials, email)

            def resume_and_send(utr):
                utr.login(force=True)
                return _wait_for_code(utr, send)

            result = await accounts.upstream(client, resume_and_send)
    accounts.save_signup(signup, client, email, result)
    return accounts.signup_status(result, signup)


def _wait_for_code(client, send):
    deadline = time.monotonic() + 10
    while True:
        result = send(client)
        if result["outcome"] != "verification_not_ready":
            return result
        wait = deadline - time.monotonic()
        if wait > 0:
            time.sleep(min(2, wait))
        if time.monotonic() >= deadline:
            return {**result, "outcome": "verification_wait_timeout"}


@router.post("/registration/verify")
async def verify(req: Code, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await limit(user.id, "verify", 8)
    signup, client, email = await accounts.pending_client(db, user.id)
    result = await accounts.upstream(client, lambda utr: utr.verify_registration_code(req.code))
    accounts.save_signup(signup, client, email, result)
    return accounts.signup_status(result, signup)


@router.get("/registration/options")
async def options(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await limit(user.id, "options", 6)
    signup, client, email = await accounts.pending_client(db, user.id)
    result = await accounts.upstream(client, UTR.get_registration_survey_options)
    accounts.save_signup(signup, client, email)
    return result


@router.post("/registration/format")
async def format_profile(req: ProfileText, user: User = Depends(get_current_user)):
    await limit(user.id, "format", 30)
    try:
        return {
            **({"first_name": normalize_name(req.first_name)} if req.first_name else {}),
            **({"last_name": normalize_name(req.last_name, surname=True)} if req.last_name else {}),
            **({"location": normalize_region(req.region)} if req.region else {}),
        }
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.post("/registration/complete")
async def complete(req: Onboarding, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await limit(user.id, "complete", 4)
    try:
        location = normalize_region(req.profile.region)
        if location != req.profile.location:
            raise ValueError("请重新选择城市，确认发送的英文地名")
        phone = re.sub(r"[\s-]+", "", req.profile.phone).removeprefix("+86")
        if not re.fullmatch(r"1[0-9]{10}", phone):
            raise ValueError("请输入 11 位中国大陆手机号")
        profile = req.profile.model_dump(exclude={"region"})
        profile.update(
            first_name=normalize_name(req.profile.first_name),
            last_name=normalize_name(req.profile.last_name, surname=True),
            location=location,
            phone="+86" + phone,
            phone_country="CN",
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    signup, client, email = await accounts.pending_client(db, user.id)
    if not signup.login_credentials:
        client.close()
        return {"state": "existing_account", "bound": False}
    result = await accounts.upstream(client, lambda utr: utr.complete_registration(
        profile=profile, survey=req.survey.model_dump(),
        player_action=req.player_action, player_id=int(req.player_id) if req.player_id else None,
    ))
    if result["state"] == "complete" and result.get("player_id"):
        return await accounts.bind(db, user.id, result, client, signup.login_credentials)
    accounts.save_signup(signup, client, email)
    return accounts.signup_status(result, signup)
