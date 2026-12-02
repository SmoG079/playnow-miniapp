from __future__ import annotations

from datetime import datetime, timezone


SLOTS = ("winner1", "loser1", "winner2", "loser2")
PENDING_RESULTS = "/v1/member/dashboard/mypendingresults"
FINAL_RESULTS = "/v2/member/dashboard/myresults"


def player_ids(value: str, size: int, field: str) -> list[int]:
    parts = [part.strip() for part in value.split(",")] if isinstance(value, str) else []
    if len(parts) != size or any(not p.isascii() or not p.isdecimal() or len(p) > 20 for p in parts):
        raise ValueError(f"{field} 必须包含 {size} 个正整数球员 ID，以英文逗号分隔")
    ids = [int(part) for part in parts]
    if any(not 0 < pid <= 2**64 - 1 for pid in ids):
        raise ValueError(f"{field} 中的球员 ID 超出有效范围")
    return ids


def _upstream_id(value: object) -> int:
    if isinstance(value, str):
        return player_ids(value, 1, "UTR ID")[0]
    if type(value) is not int or not 0 < value <= 2**64 - 1:
        raise ValueError("UTR ID 无效")
    return value


def _validate_slots(team_type: str, players: dict) -> None:
    expected = set(SLOTS if team_type == "D" else SLOTS[:2])
    if team_type not in ("S", "D") or players.keys() != expected or len(set(players.values())) != len(players):
        raise ValueError("赛果的参赛位置无效")


def score_key(score: dict) -> tuple:
    if not isinstance(score, dict) or not 1 <= len(score) <= 3 or set(score) != {str(i) for i in range(1, len(score) + 1)}:
        raise ValueError("赛果盘分格式无效")
    key = []
    for i in range(1, len(score) + 1):
        entry = score[str(i)]
        winner, loser = entry["winner"], entry["loser"]
        if any(type(n) is not int or n < 0 for n in (winner, loser)):
            raise ValueError("赛果盘分无效")
        key.append((winner, loser))
    return tuple(key)


def _statuses(raw: dict, slots: dict, fields: dict) -> dict:
    statuses = {slot: raw[fields[slot]] for slot in slots}
    if any(value is not None and (not isinstance(value, str) or len(value) > 32) for value in statuses.values()):
        raise ValueError("参赛者确认状态无效")
    return statuses


def from_utr(row: dict) -> dict:
    team = row["teamType"]
    if type(row["sportTypeId"]) is not int or row["sportTypeId"] != 1:
        raise ValueError("非网球赛果")
    players = {slot: _upstream_id(row["players"][slot]["id"]) for slot in SLOTS if row["players"].get(slot) is not None}
    _validate_slots(team, players)
    score_key(row["score"])
    if type(row["finalized"]) is not bool or type(row["isRejected"]) is not bool:
        raise ValueError("赛果缺少有效的最终状态")
    return {
        "result_id": _upstream_id(row["id"]), "team_type": team, "players": players, "score": row["score"],
        "statuses": _statuses(row, players, {slot: f"{slot}Status" for slot in SLOTS}),
        "finalized": row["finalized"], "is_rejected": row["isRejected"],
    }


def receipt_id(body: dict) -> int | None:
    try:
        return _upstream_id(body.get("id"))
    except ValueError:
        return None


def parse_result(row, matches) -> dict | None:
    try:
        result = from_utr(row)
        if matches(row, result):
            return result
    except (KeyError, TypeError, AttributeError, ValueError):
        pass
    return None


def _utc_second(value: str) -> datetime:
    date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    return date.astimezone(timezone.utc).replace(microsecond=0)


def matches_submission(row: dict, result: dict, payload: dict, result_id: int | None, member_id: int,
                       *, compare_date: bool = True) -> bool:
    if result_id is not None and result["result_id"] != result_id:
        return False
    expected_players = {slot: payload[slot]["id"] for slot in SLOTS if slot in payload}
    sets = tuple((int(payload[f"winnerSet{i}"]), int(payload[f"loserSet{i}"]))
                 for i in range(1, 4) if payload[f"winnerSet{i}"] != "")
    if result["team_type"] != payload["teamType"] or result["players"] != expected_players:
        return False
    if result["is_rejected"] or score_key(result["score"]) != sets:
        return False
    for i in range(1, len(sets) + 1):
        if f"tiebreakerSet{i}" in payload:
            score = result["score"][str(i)]
            value = score.get("tiebreak" if sets[i - 1][0] > sets[i - 1][1] else "winnerTiebreak")
            if value != int(payload[f"tiebreakerSet{i}"]):
                return False
    return (_upstream_id(row["submittingMemberId"]) == member_id
            and (result_id is not None or not compare_date or _utc_second(row["date"]) == _utc_second(payload["date"])))


def same_match(current: dict, saved: dict) -> bool:
    return all(current[k] == saved[k] for k in ("result_id", "team_type", "players", "score"))
