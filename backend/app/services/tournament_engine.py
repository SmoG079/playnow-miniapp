"""Pure, reproducible team brackets, standings and scheduling."""

from collections import defaultdict
from datetime import timedelta
import random


def knockout(teams, group=1, third_place=False):
    if len(teams) < 2:
        raise ValueError("每组至少需要两队")
    size = 1 << (len(teams) - 1).bit_length()
    slots = [None] * size
    # One entrant in every first-round match, then fill the remaining sides.
    for i, team in enumerate(teams):
        slots[2 * i if i < size // 2 else 2 * (i - size // 2) + 1] = team
    matches, previous, round_no = [], [], 1
    for i in range(size // 2):
        key = f"{group}:1:{i}"
        matches.append(
            dict(
                key=key,
                group_no=group,
                round_no=1,
                position=i,
                kind="knockout",
                team_a_id=slots[2 * i],
                team_b_id=slots[2 * i + 1],
            )
        )
        previous.append(key)
    while len(previous) > 1:
        round_no += 1
        current = []
        for i in range(len(previous) // 2):
            key = f"{group}:{round_no}:{i}"
            matches.append(
                dict(
                    key=key,
                    group_no=group,
                    round_no=round_no,
                    position=i,
                    kind="knockout",
                    source_a=previous[2 * i],
                    source_b=previous[2 * i + 1],
                )
            )
            current.append(key)
        previous = current
    if third_place and size >= 4:
        final = matches[-1]
        matches.append(
            dict(
                key=f"{group}:third",
                group_no=group,
                round_no=round_no,
                position=1,
                kind="third_place",
                source_a=final["source_a"],
                source_b=final["source_b"],
                source_outcome="loser",
            )
        )
    resolve(matches)
    return matches


def round_robin(teams, group=1):
    if len(teams) < 2:
        raise ValueError("每组至少需要两队")
    rotating = list(teams)
    if len(rotating) % 2:
        rotating.append(None)
    matches = []
    for r in range(len(rotating) - 1):
        for i in range(len(rotating) // 2):
            a, b = rotating[i], rotating[-i - 1]
            if a is not None and b is not None:
                matches.append(
                    dict(
                        key=f"{group}:{r + 1}:{i}",
                        group_no=group,
                        round_no=r + 1,
                        position=i,
                        kind="round_robin",
                        team_a_id=a,
                        team_b_id=b,
                        status="pending",
                    )
                )
        rotating = [rotating[0], rotating[-1], *rotating[1:-1]]
    return matches


def resolve(matches):
    """Resolve incoming winner/loser references. Only known empty seats count as byes."""
    by_key = {m["key"]: m for m in matches}
    for m in matches:
        ready = True
        for side in ("a", "b"):
            source = m.get(f"source_{side}")
            if source:
                parent = by_key[source]
                if parent.get("status") not in ("completed", "bye"):
                    ready = False
                    m[f"team_{side}_id"] = None
                elif m.get("source_outcome") == "loser":
                    m[f"team_{side}_id"] = next(
                        (
                            parent.get(k)
                            for k in ("team_a_id", "team_b_id")
                            if parent.get(k)
                            and parent.get(k) != parent.get("winner_id")
                        ),
                        None,
                    )
                else:
                    m[f"team_{side}_id"] = parent.get("winner_id")
        if m.get("status") == "completed":
            continue
        a, b = m.get("team_a_id"), m.get("team_b_id")
        m["status"] = "pending"
        m["winner_id"] = None
        if ready and m["kind"] != "round_robin" and (a is None or b is None):
            m["status"], m["winner_id"] = "bye", a or b
    return matches


def gold_silver_draw(opening_pairs, config):
    matches = [
        dict(key=f"1:1:{i}", group_no=1, round_no=1, position=i, kind="knockout",
             team_a_id=a, team_b_id=b)
        for i, (a, b) in enumerate(opening_pairs)
    ]
    finalists = []
    for group, outcome in ((2, "winner"), (3, "loser")):
        feeders = [m["key"] for m in matches if m["group_no"] == 1
                   and (outcome == "winner" or (m["team_a_id"] is not None and m["team_b_id"] is not None))]
        if len(feeders) == 1:
            # A one-team group can advance without scheduling a fictitious match.
            final_key = f"{group}:advance"
            matches.append(dict(key=final_key, group_no=group, round_no=2, position=0,
                                kind="advance", source_a=feeders[0], source_outcome=outcome))
        else:
            half_size = 1 << ((len(feeders) - 1).bit_length() - 1)
            paired = 2 * (len(feeders) - half_size)
            seeds = feeders[:paired:2] + feeders[paired:] + feeders[1:paired:2]
            bracket = knockout(seeds, group, config.third_place and len(feeders) >= 4)
            final_key = next(m["key"] for m in reversed(bracket) if m["kind"] == "knockout")
            for m in bracket:
                if m["round_no"] == 1:
                    m["source_a"] = m.pop("team_a_id")
                    m["source_b"] = m.pop("team_b_id")
                    m["source_outcome"] = outcome
                    if not m["source_a"] or not m["source_b"]:
                        m["kind"] = "advance"
                m["round_no"] += 1
                m["status"] = "pending"
            matches.extend(bracket)
        finalists.append(final_key)
    if config.overall_final:
        round_no = max(m["round_no"] for m in matches if m["kind"] != "advance") + 1
        matches.append(dict(key=f"4:{round_no}:0", group_no=4, round_no=round_no, position=0,
                            kind="knockout", source_a=finalists[0], source_b=finalists[1]))
    return resolve(matches)


def build_groups(groups, config):
    if config.format == "gold_silver":
        teams = groups[0]
        if len(teams) < 2:
            raise ValueError("至少需要两支已完成报名的队伍")
        middle = (len(teams) + 1) // 2
        return gold_silver_draw(zip(teams[:middle], [*teams[middle:], None]), config)
    matches = []
    for group, teams in enumerate(groups, 1):
        matches.extend(knockout(teams, group, config.third_place) if config.format == "knockout"
                       else round_robin(teams, group))
    return matches


def gold_silver_results(matches):
    ranks = []
    for group in (2, 3):
        rounds = [m for m in matches if m["group_no"] == group and m["kind"] != "third_place"]
        if rounds:
            final = max(rounds, key=lambda m: m["round_no"])
            winner = final["winner_id"]
            if final["status"] in ("completed", "bye") and winner:
                ranks.append(dict(team_id=winner, group_no=group, rank=1, tie_unresolved=False))
                loser = final.get("team_b_id") if winner == final.get("team_a_id") else final.get("team_a_id")
                if loser:
                    ranks.append(dict(team_id=loser, group_no=group, rank=2, tie_unresolved=False))
        third = next((m for m in matches if m["group_no"] == group and m["kind"] == "third_place"
                      and m["status"] == "completed"), None)
        if third:
            ranks.append(dict(team_id=third["winner_id"], group_no=group, rank=3, tie_unresolved=False))
    champion = next((m["winner_id"] for m in matches if m["group_no"] == 4
                     and m["status"] == "completed"), None)
    return ranks, champion


def build(teams, config, seed):
    rng = random.Random(seed)
    teams = list(teams)
    rng.shuffle(teams)
    groups = [[] for _ in range(config.group_count)]
    for i, team in enumerate(teams):
        groups[i % len(groups)].append(team)
    return groups, build_groups(groups, config)


def standings(teams, matches, tie_orders=None):
    scores = {t: dict(team_id=t, points=0, wins=0, draws=0, losses=0) for t in teams}
    for m in matches:
        if m["kind"] != "round_robin" or m.get("status") != "completed":
            continue
        a, b = m["team_a_id"], m["team_b_id"]
        if m.get("is_draw"):
            for t in (a, b):
                scores[t]["points"] += 0.5
                scores[t]["draws"] += 1
        else:
            winner = m["winner_id"]
            loser = b if winner == a else a
            scores[winner]["wins"] += 1
            scores[winner]["points"] += 1
            scores[loser]["losses"] += 1
    buckets = defaultdict(list)
    for row in scores.values():
        buckets[row["points"]].append(row)
    output = []
    for points in sorted(buckets, reverse=True):
        rows = buckets[points]
        resolved = len(rows) == 1
        if len(rows) == 2:
            ids = {row["team_id"] for row in rows}
            head = next(
                (
                    m
                    for m in matches
                    if m.get("status") == "completed"
                    and {m.get("team_a_id"), m.get("team_b_id")} == ids
                    and m.get("winner_id")
                ),
                None,
            )
            if head:
                rows.sort(key=lambda row: row["team_id"] != head["winner_id"])
                resolved = True
        ids = {row["team_id"] for row in rows}
        if not resolved and tie_orders and ids.issubset(set(tie_orders)):
            rows.sort(key=lambda row: tie_orders.index(row["team_id"]))
            resolved = True
        for row in rows:
            row["tie_unresolved"] = not resolved
            row["rank"] = len(output) + 1
            output.append(row)
    return output


def schedule(matches, config, start):
    by_key = {m["key"]: m for m in matches}
    courts = (
        config.courts[: config.max_parallel] if config.max_parallel else config.courts
    )
    availability = {c: start for c in courts}
    round_ends = defaultdict(dict)
    duration = timedelta(minutes=config.match_minutes)
    ordered = sorted(
        matches, key=lambda m: (m["round_no"], m["group_no"], m["position"])
    )
    for m in ordered:
        if m.get("status") == "bye" or m["kind"] == "advance":
            continue
        ready = start
        for side in ("a", "b"):
            parent = by_key.get(m.get(f"source_{side}"))
            if parent and parent.get("scheduled_end"):
                ready = max(ready, parent["scheduled_end"])
        # Keep rounds sequential within a group, or across all phases of a split draw.
        group = 0 if config.format == "gold_silver" else m["group_no"]
        ends = round_ends[group]
        ready = max(
            ready,
            max(
                (
                    end
                    for r, end in ends.items()
                    if r < m["round_no"]
                ),
                default=start,
            ),
        )
        court = min(courts, key=lambda c: max(availability[c], ready))
        m["court"] = court
        m["scheduled_at"] = max(availability[court], ready)
        m["scheduled_end"] = m["scheduled_at"] + duration
        availability[court] = m["scheduled_end"]
        ends[m["round_no"]] = max(ends.get(m["round_no"], start), m["scheduled_end"])
    return matches


def qualified_draw(qualifiers, origins, seed, third_place):
    """Backtracking first-round matching avoids same-group opponents whenever possible."""
    rng = random.Random(seed)
    ids = list(qualifiers)
    rng.shuffle(ids)
    size = 1 << (len(ids) - 1).bit_length()
    byes = size - len(ids)
    bye_teams, contested = ids[:byes], ids[byes:]
    budget = [10000]

    def pair(pool):
        budget[0] -= 1
        if budget[0] < 0:
            return None
        if not pool:
            return []
        a = pool[0]
        for b in pool[1:]:
            if origins[a] == origins[b]:
                continue
            tail = pair([v for v in pool[1:] if v != b])
            if tail is not None:
                return [(a, b), *tail]
        return None

    pairs = pair(contested)
    if pairs is None:
        pairs = list(zip(contested[::2], contested[1::2]))
    # knockout() fills first side of each pair, then second; preserve these paired positions.
    first = [a for a, b in pairs] + bye_teams
    second = [b for a, b in pairs]
    return knockout(first + second, 1, third_place)


def personal_position(teams, matches, user_id, gold_silver=False):
    team = next((t for t in teams if user_id in t.get("user_ids", [])), None)
    if not team:
        return None
    group = [m for m in matches if m["group_no"] == team["group_no"]]
    first = next(
        (
            m
            for m in group
            if m["round_no"] == 1
            and team["id"] in (m.get("team_a_id"), m.get("team_b_id"))
        ),
        None,
    )
    initial = [m for m in group if m["round_no"] == 1 and m["kind"] == "knockout"]
    group_no = team["group_no"]
    if gold_silver:
        group = matches
        if first and first["status"] in ("completed", "bye"):
            group_no = 2 if first["winner_id"] == team["id"] else 3
    half = (
        ("上半区" if first["position"] < len(initial) / 2 else "下半区")
        if first and len(initial) > 1
        else ("决赛签位" if initial else "循环组")
    )
    possible = set()
    path = []
    by_key = {m["key"]: m for m in group}
    for m in group:
        included = team["id"] in (m.get("team_a_id"), m.get("team_b_id"))
        for source in (m.get("source_a"), m.get("source_b")):
            parent = by_key.get(source)
            if source in possible and parent:
                if parent.get("status") in ("completed", "bye"):
                    included |= (
                        (parent.get("winner_id") != team["id"])
                        if m.get("source_outcome") == "loser"
                        else (parent.get("winner_id") == team["id"])
                    )
                else:
                    included = True
        if included:
            possible.add(m["key"])
            if m["kind"] != "advance":
                path.append(m)
    return {
        "team_id": team["id"],
        "group_no": group_no,
        "half": half,
        "matches": path,
    }
