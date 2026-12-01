from __future__ import annotations

import math
import re
import time
from datetime import date
from email.utils import parsedate_to_datetime
from typing import Annotated, Literal, TypedDict


REGISTRATION_TTL_SECONDS = 60
NEW_APP = "https://prod-new-app.utrsports.net"
VERIFY_BASE = "/api/web/account/emailverification"
STEPS = {"additional-info", "member-type", "sport-type", "create-player", "utr-survey"}
SEND_OUTCOMES = {"sent", "tooSoon", "alreadySent", "alreadyVerified", "dailyLimit"}
VERIFY_OUTCOMES = {"verified", "alreadyVerified", "invalid", "expired", "locked", "dailyLimit"}


class UTRRegistrationInputError(ValueError):
    """A local email registration validation message safe to show to the user."""


class RegistrationProfile(TypedDict):
    first_name: Annotated[str, "用户填写的名"]
    last_name: Annotated[str, "用户填写的姓"]
    location: Annotated[str, "用户从官网地点建议选定的显示文本"]
    phone: Annotated[str, "用户填写的含国际区号的电话"]
    phone_country: Annotated[str, "从电话解析或由用户在电话国家选择器选定的国家代码，如 CN"]
    gender: Annotated[Literal["M", "F"], "用户选择的官网性别选项"]
    birthday: Annotated[date, "用户填写的出生日期，服务端将日期字符串解析为 date"]


class RegistrationSurvey(TypedDict):
    age_started: Annotated[int, "用户填写的开始打网球年龄，官网下拉为 2–100"]
    frequency: Annotated[int, "get_registration_survey_options() 返回的 frequencyTypes[].id"]
    matches_count: Annotated[int, "get_registration_survey_options() 返回的 matchTypes[].id"]
    levels: Annotated[list[str], "get_registration_survey_options() 返回的 levelTypes[].id 转为字符串"]


def _retry_delay(body, response) -> int | None:
    value = body.get("retryAfterSeconds")
    if type(value) in (int, float) and 0 <= value < float("inf"):
        return math.ceil(value)
    header = response.headers.get("Retry-After")
    if header is not None:
        if re.fullmatch(r"[0-9]{1,10}", header):
            return int(header)
        try:
            return max(0, math.ceil(parsedate_to_datetime(header).timestamp() - time.time()))
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return None


def _profile_payload(*, first_name, last_name, location, phone, phone_country, gender, birthday) -> dict:
    fields = (first_name, last_name, location, phone, phone_country)
    if any(not isinstance(v, str) or not v.strip() for v in fields):
        raise ValueError("姓名、地点、电话和电话国家必须来自用户填写")
    if any(len(v.strip()) > 50 for v in (first_name, last_name, phone)):
        raise ValueError("姓名和电话字段分别最多 50 字符")
    if gender not in ("M", "F"):
        raise ValueError("gender 必须选官网选项 M 或 F")
    if type(birthday) is not date:
        raise ValueError("birthday 必须是 date")
    today = date.today()
    age = today.year - birthday.year - ((today.month, today.day) < (birthday.month, birthday.day))
    if age < 18:
        raise ValueError("此接口仅支持成年网球球员，未成年人须走官网流程")
    return {
        "firstName": first_name.strip(), "lastName": last_name.strip(), "location": location.strip(),
        "phone": phone.strip(), "phoneCountry": phone_country.strip(), "gender": gender,
        "month": birthday.month, "day": birthday.day, "year": birthday.year, "segment": "player",
    }


def _survey_payload(*, age_started: int, frequency: int, matches_count: int, levels: list[str]) -> dict:
    if type(age_started) is not int or not 2 <= age_started <= 100:
        raise ValueError("age_started 必须是 2–100 的整数")
    if any(type(v) is not int or v <= 0 for v in (frequency, matches_count)):
        raise ValueError("frequency 和 matches_count 须使用官网数值选项 ID")
    if not isinstance(levels, list) or not levels or any(not isinstance(v, str) or not re.fullmatch(r"[1-9][0-9]*", v) for v in levels):
        raise ValueError("levels 须为非空的官网字符串选项 ID 数组")
    if len(set(levels)) != len(levels):
        raise ValueError("levels 不可重复")
    return {"ageStarted": age_started, "frequency": frequency, "matchesCount": matches_count, "levels": list(levels)}


def _player_member_payload() -> dict:
    """GET /v1/types/all → tms.memberTypes：player 的 ID。"""
    return {"memberTypeId": 1}


def _tennis_sport_payload() -> dict:
    """GET /v1/types/all → tms.sportTypes：tennis 的 ID。"""
    return {"memberSports": [{"sportTypeId": 1}]}


class RegistrationMixin:
    _registration_expires_at = None
    _registration_resend_at = None
    _registration_signup_attempted = False

    def _registration_request(self, method, origin, path, *, authenticated=False, payload=None):
        from .client import UTRAuthError, UTRError

        try:
            response = self._request(method, origin, path, authenticated=authenticated, payload=payload)
        except UTRAuthError:
            raise
        except UTRError:
            if method == "POST":
                raise UTRError("UTR 注册请求结果未确认，请先查询状态，不要自动重发") from None
            raise
        if response.status_code == 401 and path not in ("/api/v1/account/register", "/api/auth/fetchAuthUser"):
            self._invalidate()
            raise UTRAuthError("注册会话无效，请显式恢复该账号的会话")
        return response

    def register_email(self, *, accept_terms: bool) -> dict:
        """仅开户；需要验证码时，由调用方另行发码。"""
        from .client import APP, UTRAuthError, UTRError, UTRHTTPError, _json_object

        if accept_terms is not True:
            raise UTRRegistrationInputError("请先同意 UTR 服务条款和隐私政策。")
        if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", self._email) or len(self._email) > 50:
            raise UTRRegistrationInputError("请输入有效的邮箱地址（最多 50 个字符）。")
        # Match the website's JavaScript length check in UTF-16 code units.
        password = self._password if isinstance(self._password, str) else ""
        length = len(password.encode("utf-16-le", errors="surrogatepass")) // 2
        if not 8 <= length <= 100 or not re.fullmatch(r"(?=.*[a-z])(?=.*[A-Z])(?=.*[0-9])[^\r\n\u2028\u2029]+", password):
            raise UTRRegistrationInputError("密码须为 8–100 个字符，并至少包含一个大写字母、一个小写字母和一个数字。")
        if self._session.cookies or self._account is not None or self._registration_signup_attempted:
            raise UTRError("当前实例已有会话或已尝试开户；请先核对账号状态，不要重复注册")
        path = "/api/v1/account/register"
        self._registration_signup_attempted = True
        response = self._registration_request("POST", APP, path, payload={"email": self._email, "password": self._password})
        self._check("POST", path, response)
        receipt = _json_object(response, "开户")
        if receipt.get("error"):
            raise UTRError("UTR 返回开户业务错误；请核对账号状态")
        if not self._session.cookies or receipt.get("signedIn") is False:
            return {"state": "sign_in_required", "next_step": "sign_in"}
        try:
            return self.get_registration_status()
        except UTRAuthError as exc:
            if isinstance(exc.__cause__, UTRHTTPError) and exc.__cause__.status_code == 401:
                return {"state": "sign_in_required", "next_step": "sign_in"}
            raise

    def _registration_account(self) -> dict:
        from .client import UTRAuthError, UTRError, UTRHTTPError, _json_object

        if not self._email or not any(not c.is_expired() for c in self._session.cookies):
            raise UTRAuthError("注册流程需要该邮箱自己的有效会话")
        path = "/api/auth/fetchAuthUser"
        response = self._registration_request("GET", NEW_APP, path)
        try:
            self._check("GET", path, response)
        except UTRHTTPError as exc:
            if exc.status_code == 401:
                self._invalidate()
                raise UTRAuthError("注册会话无效，请显式恢复该账号的会话") from exc
            raise
        body = _json_object(response, "注册账号查询")
        self._set_account(body)
        if any(type(body.get(key)) is not bool for key in ("emailVerificationRequired", "emailConfirmed", "onboardingCompleted")):
            raise UTRError("UTR 未返回可识别的注册状态")
        return body

    def get_registration_status(self) -> dict:
        """只读核对注册身份和官方 nextStep；不登录、不发码。"""
        from .client import API, UTRError, _json_object

        body = self._registration_account()
        result = dict(self._account)
        if body["emailVerificationRequired"]:
            return {**result, "state": "email_verification_required", "next_step": "verify_email"}
        if not body["emailConfirmed"]:
            return {**result, "state": "official_step_required", "next_step": "verify_email"}
        if body["onboardingCompleted"]:
            return {**result, "state": "complete", "next_step": None}
        path = "/v2/onboarding"
        response = self._registration_request("GET", API, path, authenticated=True)
        self._check("GET", path, response)
        status = _json_object(response, "注册引导查询")
        if status.get("error"):
            raise UTRError("UTR 注册引导查询返回业务错误")
        if status.get("onboardingCompleted") is True:
            return {**result, "state": "complete", "next_step": None}
        step = status.get("nextStep")
        name = step.get("name") if isinstance(step, dict) else None
        if not isinstance(name, str) or not name:
            raise UTRError("UTR 未返回可识别的下一步")
        return {**result, "state": "onboarding" if name in STEPS else "official_step_required", "next_step": name}

    def restore_code_window(self, code_seconds: int, cooldown: int, clock: float) -> None:
        self._registration_expires_at = clock + code_seconds
        self._registration_resend_at = clock + cooldown

    def registration_code_status(self) -> dict:
        """本地 UI 倒计时，和 UTR 验码回执分开。"""
        now = time.monotonic()
        expires = self._registration_expires_at
        wait = self._registration_resend_at
        return {
            "code_ttl_seconds": REGISTRATION_TTL_SECONDS,
            "code_remaining_seconds": max(0, math.ceil(expires - now)) if expires is not None else None,
            "resend_in_seconds": max(0, math.ceil(wait - now)) if wait is not None else None,
        }

    def send_registration_code(self) -> dict:
        return self._send_registration_code("initial")

    def resend_registration_code(self) -> dict:
        return self._send_registration_code("resend")

    def _send_registration_code(self, trigger: str) -> dict:
        remaining = self.registration_code_status()["resend_in_seconds"]
        if remaining:
            return self._code_reply("tooSoon", delay=remaining)
        account = self._registration_account()
        if not account["emailVerificationRequired"]:
            if account["emailConfirmed"]:
                return self._code_reply("alreadyVerified", sent=False)
            return self._code_reply("official_step_required", sent=False)
        outcome, delay, response = self._email_verification("send", {"trigger": trigger}, SEND_OUTCOMES)
        now = time.monotonic()
        if outcome == "sent":
            self._registration_expires_at = now + REGISTRATION_TTL_SECONDS
            self._registration_resend_at = now + max(REGISTRATION_TTL_SECONDS, delay or 0)
        elif outcome in {"tooSoon", "alreadySent"}:
            self._registration_resend_at = now + (delay if delay is not None else REGISTRATION_TTL_SECONDS)
        elif delay is not None and outcome in {"dailyLimit", "rate_limited"}:
            self._registration_resend_at = now + delay
        return self._code_reply(outcome, sent=outcome == "sent", delay=delay, response=response)

    def _email_verification(self, action, payload, outcomes):
        from .client import UTRError

        path = f"{VERIFY_BASE}/{action}"
        try:
            response = self._registration_request("POST", NEW_APP, path, payload=payload)
        except UTRError as error:
            from .client import UTRAuthError

            if isinstance(error, UTRAuthError):
                raise
            return "outcome_unknown", None, None
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        outcome = body.get("outcome")
        if response.status_code == 429:
            outcome = "rate_limited"
        elif response.status_code == 408 or response.status_code >= 500 or 300 <= response.status_code < 400:
            outcome = "outcome_unknown"
        elif not 200 <= response.status_code < 300:
            self._check("POST", path, response)
        elif not isinstance(outcome, str) or outcome not in outcomes:
            outcome = "outcome_unknown"
        return outcome, _retry_delay(body, response), response

    def _code_reply(self, outcome, *, sent=False, delay=None, response=None) -> dict:
        verified = outcome in {"verified", "alreadyVerified"}
        if verified:
            self._registration_expires_at = self._registration_resend_at = None
        return {
            "outcome": outcome, "sent": sent, "verified": verified,
            "retry_after_seconds": delay, "http_status": response.status_code if response is not None else None,
            "retry_after": response.headers.get("Retry-After") if response is not None else None,
            "next_step": "registration_status" if verified else "official_step_required" if outcome == "official_step_required" else "verify_email",
            **self.registration_code_status(),
        }

    def verify_registration_code(self, code: str) -> dict:
        if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError("验证码须为六位数字字符串")
        # A code may have been issued by UTR before PlayNow started its timer.
        # UTR decides whether the submitted code is expired.
        if self._account is None:
            account = self._registration_account()
            if not account["emailVerificationRequired"]:
                return self._code_reply("alreadyVerified" if account["emailConfirmed"] else "official_step_required")
        outcome, delay, response = self._email_verification("verify", {"code": code}, VERIFY_OUTCOMES)
        if outcome == "expired":
            self._registration_expires_at = time.monotonic()
        if delay is not None and outcome in {"locked", "dailyLimit", "rate_limited"}:
            minimum = self._registration_resend_at or 0
            self._registration_resend_at = max(minimum, time.monotonic() + delay)
        return self._code_reply(outcome, delay=delay, response=response)

    def _onboarding_post(self, step, endpoint, payload):
        status = self.get_registration_status()
        if status["state"] != "onboarding" or status["next_step"] != step:
            return {**status, "submitted": False}
        if callable(payload):
            payload = payload(status)
        return self._submit_onboarding_step(step, endpoint, payload)

    def _submit_onboarding_step(self, step: str, endpoint: str, payload: dict) -> dict:
        from .client import API, UTRError

        path = f"/v2/onboarding/{endpoint}"
        response = self._registration_request("POST", API, path, authenticated=True, payload=payload)
        self._check("POST", path, response)
        if response.content:
            try:
                body = response.json()
            except ValueError:
                raise UTRError("资料提交回执无法解析；请先查注册状态，不要重发") from None
            if not isinstance(body, dict) or body.get("error"):
                raise UTRError("UTR 未确认资料提交成功；请先查注册状态，不要重发")
        return {**self.get_registration_status(), "submitted": True, "submitted_step": step}

    def submit_registration_profile(self, *, first_name, last_name, location, phone, phone_country, gender, birthday):
        """资料由用户填写；字段来源见 RegistrationProfile。"""
        return self._onboarding_post("additional-info", "additional-info", _profile_payload(
            first_name=first_name, last_name=last_name, location=location, phone=phone,
            phone_country=phone_country, gender=gender, birthday=birthday,
        ))

    def select_registration_player(self) -> dict:
        """普通球员 ID 1 来自 GET /v1/types/all 的 tms.memberTypes。"""
        return self._onboarding_post("member-type", "member-type", _player_member_payload())

    def select_registration_tennis(self) -> dict:
        """网球 ID 1 来自 GET /v1/types/all 的 tms.sportTypes。"""
        return self._onboarding_post("sport-type", "sport-type", _tennis_sport_payload())

    def create_registration_player(self) -> dict:
        """会员 ID 从已认证账号取得，不由用户填写。"""
        return self._onboarding_post("create-player", "create-player", lambda status: {"memberId": status["member_id"]})

    def claim_registration_player(self, player_id: int) -> dict:
        """player_id 取自用户已核对属于本人的 UTR 球员档案。"""
        from .client import _id

        player_id = _id(player_id, "player_id")
        return self._onboarding_post("create-player", "claim-player", lambda status: {
            "memberId": status["member_id"], "selectedPlayerId": player_id,
        })

    def submit_registration_survey(self, *, age_started: int, frequency: int, matches_count: int, levels: list[str]) -> dict:
        """问卷答案由用户填写；选项 ID 来源见 RegistrationSurvey。"""
        return self._onboarding_post("utr-survey", "utr-survey", _survey_payload(
            age_started=age_started, frequency=frequency, matches_count=matches_count, levels=levels,
        ))

    def get_registration_survey_options(self) -> dict:
        """从官网公开字典读取三个选项数组，不要求会话。"""
        from .client import API, UTRError, _json_object

        path = "/v1/types/utr-range"
        response = self._request("GET", API, path, authenticated=False)
        self._check("GET", path, response)
        body = _json_object(response, "网球问卷字典")
        options = {}
        for key in ("frequencyTypes", "matchTypes", "levelTypes"):
            rows = body.get(key)
            if not isinstance(rows, list) or not rows or any(
                not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0
                or not isinstance(row.get("label"), str) for row in rows
            ):
                raise UTRError(f"官网问卷字典缺少有效的 {key}")
            options[key] = rows
        return options

    def complete_registration(
        self,
        *,
        profile: RegistrationProfile,
        survey: RegistrationSurvey,
        player_action: Annotated[Literal["create", "claim"] | None, "用户在官网要求建档时选择新建或认领"] = None,
        player_id: Annotated[int | None, "仅认领：用户从本人已核对的 UTR 球员档案取得"] = None,
    ) -> dict:
        """用验邮后的独立会话完成成年网球引导，不登录或发码。

        profile 和 survey 由用户提交，字段来源见对应类型。会员 ID、当前球员
        和下一步来自 get_registration_status()，不接受外部传入。
        """
        from .client import UTRError, _id

        def result(status, **extras):
            if status["state"] == "complete" and status["player_id"] is None:
                raise UTRError("官网已标记引导完成，但未核实球员 ID；请查询账号，不要重发")
            return {**status, "completed_steps": completed_steps, "required_inputs": [], **extras}

        status = self.get_registration_status()
        completed_steps: list[str] = []
        if status["state"] != "onboarding":
            return result(status)

        profile_payload = _profile_payload(**profile)
        survey_payload = _survey_payload(**survey)
        if player_action not in (None, "create", "claim"):
            raise ValueError("player_action 必须是 create 或 claim")
        if player_id is not None:
            if player_action != "claim":
                raise ValueError("仅认领本人档案时可传 player_id")
            player_id = _id(player_id, "player_id")
        options = self.get_registration_survey_options()
        for field, key in (("frequency", "frequencyTypes"), ("matchesCount", "matchTypes")):
            if survey_payload[field] not in {row["id"] for row in options[key]}:
                raise ValueError(f"{field} 不在官网当前问卷选项内")
        if not set(survey_payload["levels"]) <= {str(row["id"]) for row in options["levelTypes"]}:
            raise ValueError("levels 包含不在官网当前问卷字典内的选项")

        payloads = {
            "additional-info": profile_payload,
            "member-type": _player_member_payload(),
            "sport-type": _tennis_sport_payload(),
            "utr-survey": survey_payload,
        }
        while status["state"] == "onboarding":
            step = status["next_step"]
            if step in completed_steps:
                return result(status, state="not_advanced")
            endpoint = step
            if step == "create-player":
                if status["player_id"] is not None:
                    return result(status, state="official_step_required")
                if player_action is None:
                    return result(status, state="input_required", required_inputs=["player_action"])
                if player_action == "claim" and player_id is None:
                    return result(status, state="input_required", required_inputs=["player_id"])
                payload = {"memberId": status["member_id"]}
                if player_action == "claim":
                    endpoint = "claim-player"
                    payload["selectedPlayerId"] = player_id
            else:
                payload = payloads[step]
            status = self._submit_onboarding_step(step, endpoint, payload)
            if status["next_step"] == step:
                return result(status, state="not_advanced")
            completed_steps.append(step)
        return result(status)
