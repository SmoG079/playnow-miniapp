from __future__ import annotations

import math
import time
from collections.abc import Callable, Sequence
from datetime import datetime, timezone

import requests

from app.services.utr_profile import normalize_name

from . import _results
from ._cookies import UTR_DOMAINS, decode_cookies, encode_cookies, jwt_expiry, utc_expiry
from ._registration import RegistrationMixin


APP = "https://app.utrsports.net"
API = "https://api.utrsports.net"
SCORE_PATH = "/v1/score/submit"


class UTRError(RuntimeError):
    pass


class UTRAuthError(UTRError):
    pass


class UTRLoginError(UTRAuthError):
    """Login failure with an app-authored message safe to show to the account owner."""


class UTRHTTPError(UTRError):
    def __init__(self, method: str, path: str, response: requests.Response):
        self.status_code = response.status_code
        self.retry_after = response.headers.get("Retry-After")
        super().__init__(f"UTR {method} {path} 返回 HTTP {self.status_code}")


class UTRScoreOutcomeUnknown(UTRError):
    pass


def _json_object(response: requests.Response, operation: str) -> dict:
    try:
        body = response.json()
    except ValueError:
        raise UTRError(f"UTR {operation} 未返回有效 JSON") from None
    if not isinstance(body, dict):
        raise UTRError(f"UTR {operation} 返回的 JSON 不是对象")
    return body


def _id(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} 必须是正整数")
    return value


def _player_name(profile: dict) -> str | None:
    names = (profile.get("firstName"), profile.get("lastName"))
    if not all(isinstance(name, str) and name.strip() for name in names):
        return None
    try:
        first_name = normalize_name(names[0])
        last_name = normalize_name(names[1], surname=True)
    except ValueError:
        return None
    return f"{first_name} {last_name}"


def _score_date(played_at: datetime | None) -> str:
    if played_at is None:
        played_at = datetime.now(timezone.utc)
    if not isinstance(played_at, datetime) or played_at.utcoffset() is None:
        raise ValueError("played_at 必须是带时区的 datetime")
    return played_at.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _score_payload(
    date: str,
    team_type: str,
    players: dict[str, int],
    sets: Sequence[tuple[int, int]],
    exclude_from_rating: bool,
    tiebreaks: dict[int, int] | None,
) -> dict:
    if len(set(players.values())) != len(players):
        raise ValueError("参赛位置不能填写同一球员")
    if type(exclude_from_rating) is not bool:
        raise ValueError("exclude_from_rating 必须是布尔值")
    if not 1 <= len(sets) <= 3:
        raise ValueError("必须提供 1 至 3 盘比分")
    payload = {
        "date": date,
        "teamType": team_type,
        "isWinner": True,
        **{slot: {"id": player_id} for slot, player_id in players.items()},
        "resultSourceType": 1,
        "excludeFromRating": exclude_from_rating,
        "completed": True,
        "sportTypeId": 1,
    }
    won = 0
    for i, (a, b) in enumerate(sets, start=1):
        if type(a) is not int or type(b) is not int or min(a, b) < 0 or a == b:
            raise ValueError(f"第 {i} 盘必须提供两个不同的非负整数")
        if {a, b} == {3, 4}:
            raise ValueError(f"第 {i} 盘不能以 4:3 或 3:4 结束。四局制打到 3:3 后不能仅领先一局完赛。")
        if {a, b} == {5, 6}:
            raise ValueError(f"第 {i} 盘不能以 6:5 结束。5:5 后须领先两局，6:6 时进入抢七。")
        won += a > b
        payload[f"winnerSet{i}"] = str(a)
        payload[f"loserSet{i}"] = str(b)
    if won * 2 <= len(sets):
        raise ValueError("winner_player_id 对应的球员必须赢下多数盘")
    for i in range(len(sets) + 1, 4):
        payload[f"winnerSet{i}"] = ""
        payload[f"loserSet{i}"] = ""
    for i, points in (tiebreaks or {}).items():
        if type(i) is not int or not 1 <= i <= len(sets) or set(sets[i - 1]) != {6, 7}:
            raise ValueError("tiebreaks 的键必须指向比分为 7:6 或 6:7 的盘")
        if type(points) is not int or points < 0:
            raise ValueError("抢七负方得分必须是非负整数")
        payload[f"tiebreakerSet{i}"] = str(points)
    return payload


class UTR(RegistrationMixin):
    """使用 UTR Sports 网站会话的同步网球客户端。一个实例只用于一个账号。"""

    def __init__(
        self,
        email: str | None = None,
        password: str | None = None,
        *,
        cookies: bytes | None = None,
        timeout: float = 15,
        request_interval: float = 1,
    ) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout 必须是正数")
        if not math.isfinite(request_interval) or request_interval < 0:
            raise ValueError("request_interval 必须是非负数")
        self._email = (email or "").strip()
        self._password = password
        self._timeout = timeout
        self._interval = request_interval
        self._next_request = 0.0
        self._account: dict[str, int | None] | None = None
        self.player_name: str | None = None
        self._session = requests.Session()
        if cookies is not None:
            for cookie in decode_cookies(cookies):
                self._session.cookies.set_cookie(cookie)

    def export_cookies(self) -> bytes:
        return encode_cookies(self._session.cookies)

    def __enter__(self) -> UTR:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        self._session.close()

    def _jwt_cookie(self):
        return next(
            (c for c in self._session.cookies if c.domain == ".utrsports.net" and c.path == "/"
             and c.name == "jwt" and c.secure and c.value),
            None,
        )

    def _invalidate(self) -> None:
        self._account = None
        self.player_name = None
        self._session.cookies.clear()

    def session_status(self) -> dict:
        """仅报告本地会话元数据，不发请求，不返回 Cookie 值。"""
        now = time.time()
        jwt = self._jwt_cookie()
        token_expiry = jwt_expiry(jwt) if jwt is not None else None
        deadlines = [t for t in (jwt.expires, token_expiry) if t is not None] if jwt is not None else []
        expires = min(deadlines, default=None)
        state = "missing" if jwt is None else "unverified"
        if jwt is not None:
            if expires is not None and expires <= now:
                state = "expired"
            elif self._account is not None:
                state = "ready"
        return {
            "state": state,
            "expires_at": utc_expiry(expires),
            "jwt_expires_at": utc_expiry(token_expiry),
            "cookies": [
                {
                    "name": c.name,
                    "domain": c.domain,
                    "path": c.path,
                    "secure": c.secure,
                    "session_only": c.discard,
                    "expires_at": utc_expiry(c.expires),
                    "expired": c.is_expired(now),
                }
                for c in self._session.cookies
                if c.domain.lstrip(".").lower() in UTR_DOMAINS
            ],
        }

    def _request(self, method: str, origin: str, path: str, *, authenticated: bool, payload: dict | None = None):
        headers = {"Accept": "application/json", "Origin": APP, "Referer": APP + "/"}
        if authenticated:
            cookie = self._jwt_cookie()
            if cookie is None:
                raise UTRAuthError("没有可用的 UTR jwt Cookie")
            headers["Authorization"] = "Bearer " + cookie.value
        wait = self._next_request - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self._next_request = time.monotonic() + self._interval
        try:
            return self._session.request(
                method, origin + path, headers=headers, json=payload, timeout=self._timeout, allow_redirects=False
            )
        except requests.RequestException:
            if path == SCORE_PATH:
                raise UTRScoreOutcomeUnknown("比分提交结果不明；请先到官网核对，不要直接重发") from None
            raise UTRError(f"UTR {method} {path} 请求失败") from None

    @staticmethod
    def _check(method: str, path: str, response: requests.Response) -> None:
        if not 200 <= response.status_code < 300:
            raise UTRHTTPError(method, path, response)

    def _set_account(self, body: dict) -> None:
        try:
            member_id = _id(body["id"], "member_id")
            email = body["email"]
            claimed = body["claimedPlayer"]
            player_id = None if claimed is None else _id(claimed["playerId"], "player_id")
            if not isinstance(email, str) or not email:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise UTRAuthError("UTR 登录响应缺少有效的账户身份字段") from None
        if self._email and email.casefold() != self._email.casefold():
            raise UTRAuthError("UTR 会话所属账户与配置邮箱不一致；请为不同账号使用不同的会话文件")
        self._account = {"member_id": member_id, "player_id": player_id}
        self.player_name = _player_name(claimed) if isinstance(claimed, dict) else None

    def login(self, *, force: bool = False) -> dict[str, int | None]:
        """返回登录用户的 member_id 和已认领档案的 player_id。"""
        state = self.session_status()["state"]
        if not force and state == "ready":
            return dict(self._account)
        if not force and state == "unverified":
            path = "/v1/auth/current"
            response = self._request("GET", API, path, authenticated=True)
            if response.status_code != 401:
                self._check("GET", path, response)
                self._set_account(_json_object(response, "账户查询"))
                return dict(self._account)
        if not self._email or not self._password:
            raise UTRAuthError("会话不可用；请重新登录")
        self._invalidate()
        path = "/api/v1/auth/login"
        response = self._request(
            "POST", APP, path, authenticated=False, payload={"email": self._email, "password": self._password}
        )
        self._check("POST", path, response)
        try:
            body = _json_object(response, "登录")
            if body.get("mfaToken"):
                raise UTRLoginError("UTR 要求额外的安全验证，请先在 UTR 官网完成验证后再试。")
            if self.session_status()["state"] != "unverified":
                raise UTRLoginError("UTR 未返回有效登录会话，请先确认能在 UTR 官网正常登录，再回到小程序重试。")
            try:
                self._set_account(body.get("member", body))
            except UTRAuthError:
                raise UTRLoginError("无法核对 UTR 账号身份，请确认使用的是本人 UTR 账号。") from None
        except UTRError:
            self._invalidate()
            raise
        return dict(self._account)

    def _player(self) -> int:
        player = self.login()["player_id"]
        if player is None:
            raise UTRAuthError("UTR 账号尚未认领球员档案")
        return player

    def _read_player(self, path_template: str) -> dict:
        path = path_template.format(player_id=self._player())
        response = self._request("GET", API, path, authenticated=True)
        if response.status_code == 401:
            self._invalidate()
            path = path_template.format(player_id=self._player())
            response = self._request("GET", API, path, authenticated=True)
            if response.status_code == 401:
                self._invalidate()
        self._check("GET", path, response)
        return _json_object(response, "球员查询")

    def get_public_player_name(self, player_id: int) -> str | None:
        path = f"/v1/player/{_id(player_id, 'player_id')}/profile"
        response = self._request("GET", API, path, authenticated=False)
        self._check("GET", path, response)
        profile = _json_object(response, "球员查询")
        return _player_name(profile) if profile.get("id") == player_id else None

    def get_profile(self) -> dict:
        profile = self._read_player("/v1/player/{player_id}/profile")
        self.player_name = _player_name(profile) or self.player_name
        if "myUtrSingles" not in profile:
            raise UTRError("UTR 球员档案缺少 myUtrSingles")
        rating = profile["myUtrSingles"]
        if rating is not None and (type(rating) not in (float, int) or not math.isfinite(rating)):
            raise UTRError("UTR 球员档案的 myUtrSingles 不是有效数值")

        # The activity overview covers a different set of matches than the player profile.
        played = won = lost = 0
        for field, match_type in (("resultCountsSingles", "s"), ("resultCountsDoubles", "d")):
            counts = profile.get(field)
            if not isinstance(counts, list):
                raise UTRError("UTR 球员档案缺少按年统计的赛果场次")
            years = set()
            for entry in counts:
                if not isinstance(entry, dict):
                    raise UTRError("UTR 球员档案的年度场次格式无效")
                year, count = entry.get("key"), entry.get("value")
                if type(year) is not int or not 1900 <= year <= 9999 or year in years or type(count) is not int or count < 0:
                    raise UTRError("UTR 球员档案的年度场次格式无效")
                years.add(year)
                if count == 0:
                    continue
                results = self._read_player(
                    f"/v4/player/{{player_id}}/results?year={year}&sportTypeId=1&type={match_type}"
                )
                wins, losses = results.get("wins"), results.get("losses")
                if any(type(value) is not int or value < 0 for value in (wins, losses)):
                    raise UTRError("UTR 赛果缺少有效的年度胜负统计")
                played += count
                won += wins
                lost += losses

        body = self._read_player("/stats/volumetric/v1/Player/{player_id}/overview")
        try:
            overview = body["data"]
            sports = [] if overview is None else [s for s in overview["sports"] if s["sportKey"] == "tennis"]
            if not sports and played == 0:
                rank = None
            else:
                (sport,) = sports
                rank = sport["rank"]
            rank_value, rank_label = (None, None) if rank is None else (rank["value"], rank["label"])
        except (KeyError, TypeError, ValueError):
            raise UTRError("UTR 活跃度概览未返回有效的网球排名") from None
        rating_range = None
        utr_range = profile.get("utrRange")
        if played == 0 and rating in (None, 0) and isinstance(utr_range, dict):
            lower, upper = utr_range.get("minUtr"), utr_range.get("maxUtr")
            if all(type(value) in (int, float) for value in (lower, upper)) and 0 < lower < upper <= 99.99:
                endpoints = [f"{value:.2f}".removesuffix("0") for value in (lower, upper)]
                if endpoints[0] != endpoints[1]:
                    rating_range = "–".join(endpoints)
                    rating = None
        return {**self._account, "rating": rating, "rating_range": rating_range, "played": played, "won": won, "lost": lost,
                "activity_rank": rank_value, "activity_rank_label": rank_label}

    def _require_cookie_session(self) -> dict:
        state = self.session_status()["state"]
        if state == "ready":
            return self._account
        if state != "unverified":
            raise UTRAuthError("UTR 会话缺失或过期，请更新 Cookie")
        path = "/v1/auth/current"
        response = self._request("GET", API, path, authenticated=True)
        if response.status_code == 401:
            self._invalidate()
            raise UTRAuthError("UTR 会话已被拒绝，请更新 Cookie")
        self._check("GET", path, response)
        self._set_account(_json_object(response, "账户查询"))
        if self.session_status()["state"] != "ready":
            self._invalidate()
            raise UTRAuthError("UTR 会话缺失或过期，请更新 Cookie")
        return self._account

    def _find_results(self, matches: Callable[[dict, dict], bool]) -> dict:
        found = {}
        for path in (_results.FINAL_RESULTS, _results.PENDING_RESULTS):
            response = self._request("GET", API, path, authenticated=True)
            if response.status_code == 401:
                self._invalidate()
                raise UTRAuthError("UTR 会话已被拒绝，请更新 Cookie")
            self._check("GET", path, response)
            try:
                rows = response.json()
            except ValueError:
                raise UTRError("UTR 赛果未返回有效 JSON") from None
            if not isinstance(rows, list):
                raise UTRError("UTR 赛果响应不是列表")
            for row in rows:
                result = _results.parse_result(row, matches)
                if result is not None:
                    found.setdefault(result["result_id"], result)
        return found

    def _find_result(self, matches: Callable[[dict, dict], bool]) -> dict | None:
        found = self._find_results(matches)
        if len(found) > 1:
            raise UTRError("UTR 有多条匹配的赛果，无法可靠核对")
        return next(iter(found.values()), None)

    def _confirm_once(self, saved: dict, slot: str) -> dict:
        path = f"/v1/score/{saved['result_id']}/accept"

        def accepted(_, current):
            return (_results.same_match(current, saved) and not current["is_rejected"]
                    and current["statuses"][slot] == "accepted")

        try:
            response = self._request("POST", API, path, authenticated=True)
        except UTRError:
            response = None
        if response is not None:
            status = response.status_code
            if status == 401:
                self._invalidate()
                raise UTRAuthError("UTR 会话已被拒绝，请更新 Cookie；未重发确认")
            if 400 <= status < 500 and status != 408:
                self._check("POST", path, response)
            if 200 <= status < 300:
                try:
                    body = response.json()
                except ValueError:
                    body = None
                if isinstance(body, dict) and body.get("error"):
                    raise UTRError("UTR 返回确认业务错误；未重发确认")
                result = _results.parse_result(body, accepted)
                if result is not None:
                    return result
        try:
            result = self._find_result(accepted)
        except UTRError as exc:
            raise UTRScoreOutcomeUnknown(f"赛果 {saved['result_id']} 确认结果不明；只读核对，不要重发") from exc
        if result is None:
            raise UTRScoreOutcomeUnknown(f"赛果 {saved['result_id']} 尚未核实确认状态；只读核对，不要重发")
        return result

    def existing_score_ids(self, payload: dict, player_id: int) -> list[int]:
        account = self._require_cookie_session()
        if account["player_id"] != player_id:
            raise UTRAuthError("报分会话与参赛球员不匹配")
        return sorted(self._find_results(lambda row, result: _results.matches_submission(
            row, result, payload, None, account["member_id"], compare_date=False)))

    def reconcile_score(self, payload: dict, result_id: int | None = None, *, existing_ids: list[int] | None = None) -> dict | None:
        account = self._require_cookie_session()
        return self._find_result(
            lambda row, result: (existing_ids is None or result_id is not None or result["result_id"] not in existing_ids)
            and _results.matches_submission(row, result, payload, result_id, account["member_id"],
                                            compare_date=existing_ids is None)
        )

    def report_score(self, payload: dict, *, existing_ids: list[int] | None = None, player_id: int | None = None) -> dict | None:
        account = self._require_cookie_session()
        if player_id is not None and account["player_id"] != player_id:
            raise UTRAuthError("报分会话与参赛球员不匹配")
        result_id = None
        try:
            receipt = self._submit_score(payload)
        except UTRScoreOutcomeUnknown:
            pass
        else:
            body = receipt["body"]
            result_id = _results.receipt_id(body)
            if existing_ids is not None and result_id in existing_ids:
                raise UTRScoreOutcomeUnknown("UTR 返回的赛果在本次提交前已存在")
            result = _results.parse_result(
                body, lambda row, result: _results.matches_submission(row, result, payload, result_id, account["member_id"])
            )
            if result is not None:
                return result
        try:
            return self.reconcile_score(payload, result_id, existing_ids=existing_ids)
        except UTRError as exc:
            raise UTRScoreOutcomeUnknown("UTR 写入回执尚未核实") from exc

    def confirm_score(self, saved: dict, slot: str, *, reconcile_only: bool = False) -> dict | None:
        account = self._require_cookie_session()
        if saved["players"][slot] != account["player_id"]:
            raise UTRAuthError("当前账号与待确认球员不匹配")
        if reconcile_only:
            return self._find_result(lambda _, current: _results.same_match(current, saved))
        if saved["finalized"] or saved["statuses"][slot] == "accepted":
            return saved
        return self._confirm_once(saved, slot)

    def _submit_score(self, payload: dict) -> dict:
        response = self._request("POST", API, SCORE_PATH, authenticated=True, payload=payload)
        status = response.status_code
        if status == 408 or status >= 500 or 300 <= status < 400:
            raise UTRScoreOutcomeUnknown(f"比分提交返回 HTTP {status}，结果不明；请先到官网核对，不要直接重发")
        if status == 401:
            self._invalidate()
        self._check("POST", SCORE_PATH, response)
        try:
            body = _json_object(response, "比分提交")
        except UTRError:
            raise UTRScoreOutcomeUnknown(f"比分提交返回 HTTP {status} 但响应不是 JSON 对象；请先到官网核对") from None
        if body.get("error"):
            raise UTRError("UTR 返回比分提交业务错误；请到官网核对")
        return {"status_code": status, "body": body}
