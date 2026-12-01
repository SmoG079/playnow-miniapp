from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from http.cookiejar import Cookie


UTR_DOMAINS = {"utrsports.net", "app.utrsports.net", "api.utrsports.net", "prod-new-app.utrsports.net"}


def decode_cookies(text: str | bytes):
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("cookies"), list):
        raise ValueError("invalid UTR cookie data")
    for record in data["cookies"]:
        cookie = Cookie(**record)
        if cookie.domain.lstrip(".").lower() in UTR_DOMAINS:
            yield cookie


def encode_cookies(cookies) -> bytes:
    records = []
    for cookie in cookies:
        if cookie.domain.lstrip(".").lower() in UTR_DOMAINS:
            record = dict(vars(cookie))
            record["rest"] = record.pop("_rest")
            records.append(record)
    return json.dumps({"version": 1, "cookies": records}).encode()


def utc_expiry(timestamp: int | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def jwt_expiry(cookie: Cookie) -> int | None:
    # exp 只用于本地提前判断过期；有效性由 UTR 服务器验证。
    try:
        segment = cookie.value.split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
        expiry = payload["exp"]
        if type(expiry) is int and 0 < expiry <= 253402300799:
            return expiry
    except (IndexError, KeyError, TypeError, ValueError):
        pass
    return None
