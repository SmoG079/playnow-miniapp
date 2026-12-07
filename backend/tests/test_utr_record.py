"""Real authentication and role boundaries for the UTR preview; no fake results."""
from decimal import Decimal
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from pydantic import SecretStr
from app.api.v1 import tournaments, users
from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import create_access_token
from app.models.models import User, UserRole, UserUtrRecord, UtrConnection
from tests.test_post_booking_permissions import db


@pytest.mark.asyncio
async def test_utr_record_requires_authenticated_platform_admin(db):
    app = FastAPI(); app.include_router(users.router)
    app.dependency_overrides[get_db] = lambda: db
    admin = await db.get(User, '1')
    admin.role = UserRole.platform_admin
    admin.utr_rating = Decimal('3.40'); admin.ntrp_level = Decimal('5.0')
    await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://isolated') as client:
        assert (await client.get('/users/me/utr-record')).status_code == 401
        assert (await client.get('/users/me/utr-record', headers={'Authorization':'Bearer invalid'})).status_code == 401
        normal = {'Authorization':'Bearer '+create_access_token('2')}
        assert (await client.get('/users/me/utr-record', headers=normal)).status_code == 403
        guest = await db.get(User, '2'); guest.role = UserRole.club_admin; await db.commit()
        assert (await client.get('/users/me/utr-record', headers=normal)).status_code == 403
        headers = {'Authorization':'Bearer '+create_access_token('1')}
        response = await client.get('/users/me/utr-record', headers=headers)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data['rating'] == 3.4 and data['ntrp_level'] == 5.0
        assert all(data[key] is None for key in ('matches_played','wins','losses','world_rank','age_group'))
        assert 'phone' not in data and 'openid' not in data
        # Changing the stored role revokes access even with the same valid token.
        admin.role = UserRole.user; await db.commit()
        assert (await client.get('/users/me/utr-record', headers=headers)).status_code == 403


@pytest.mark.asyncio
async def test_trial_user_can_read_and_refresh_only_their_record(db, monkeypatch):
    app = FastAPI()
    app.include_router(users.router)
    app.include_router(tournaments.router)
    app.dependency_overrides[get_db] = lambda: db
    viewer = await db.get(User, '2')
    other = await db.get(User, '1')
    other.utr_rating = Decimal('8.00')
    viewer.utr_rating = Decimal('3.00')
    db.add(UtrConnection(user_id=viewer.id, player_id="123", member_id="456", cookies=b"test"))
    await db.commit()

    class BoundClient:
        player_name = "NEW PLAYER"
        profile = {"player_id": 123, "member_id": 456, "rating": None, "rating_range": "1.0–3.0",
                   "played": 0, "won": 0, "lost": 0, "activity_rank": None, "activity_rank_label": None}

        def get_profile(self):
            return self.profile

        def export_cookies(self):
            return b"updated test session"

        def session_status(self):
            return {"expires_at": None}

    async def upstream(client, operation):
        return operation(client)

    async def rate_limit(*args):
        pass

    settings = get_settings()
    monkeypatch.setattr(settings, "UTR_ENABLED", False)
    monkeypatch.setattr(settings, "UTR_SESSION_KEY", SecretStr(Fernet.generate_key().decode()))
    monkeypatch.setattr(users.utr_accounts, "restore", lambda _: BoundClient())
    monkeypatch.setattr(users.utr_accounts, "upstream", upstream)
    monkeypatch.setattr(users, "check_rate_limit", rate_limit)
    path = "/users/me/utr-record"
    trial = {"mini_program_env": "trial", "user_id": other.id}
    headers = {"Authorization": "Bearer " + create_access_token(viewer.id)}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://isolated") as client:
        assert (await client.get(path, headers=headers, params=trial)).status_code == 403
        monkeypatch.setattr(settings, "UTR_ENABLED", True)
        assert (await client.get(path, params=trial)).status_code == 401
        assert (await client.get(path, headers=headers)).status_code == 200
        before = await client.get(path, headers=headers, params=trial)
        assert before.status_code == 200 and before.json()["rating"] == 3.0
        estimated = await client.post(path + "/refresh", headers=headers, params=trial)
        assert estimated.status_code == 200 and estimated.json()["rating_range"] == "1.0–3.0"
        assert estimated.json()["rating"] is None and estimated.json()["matches_played"] == 0
        await db.commit()
        db.expire_all()
        cached = await client.get(path, headers=headers, params=trial)
        assert cached.json()["rating_range"] == "1.0–3.0"
        assert (await db.get(UtrConnection, "2")).player_name == "NEW PLAYER"
        BoundClient.profile.update(rating=3.17, rating_range=None, played=5, won=1, lost=4)
        refreshed = await client.post(path + "/refresh", headers=headers)
        assert refreshed.status_code == 200 and refreshed.json()["rating"] == 3.17
        assert refreshed.json()["rating_range"] is None
        assert refreshed.json()["matches_played"] == 5
        await db.refresh(other)
        assert other.utr_rating == Decimal('8.00')
        assert (await client.post("/tournaments/1/matches/1/utr-retry", headers=headers, params=trial)).status_code == 403


@pytest.mark.asyncio
async def test_no_database_rating_is_presented_as_zero_or_derived_from_ntrp(db):
    app = FastAPI(); app.include_router(users.router)
    app.dependency_overrides[get_db] = lambda: db
    admin = await db.get(User, '1'); admin.role = UserRole.platform_admin
    admin.utr_rating = None; admin.ntrp_level = Decimal('4.5'); await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://isolated') as client:
        response = await client.get('/users/me/utr-record', headers={'Authorization':'Bearer '+create_access_token('1')})
    assert response.status_code == 200
    assert response.json()['rating'] is None
    assert response.json()['ntrp_level'] == 4.5


@pytest.mark.asyncio
async def test_stored_official_statistics_preserve_real_zero_and_null(db):
    app = FastAPI(); app.include_router(users.router)
    app.dependency_overrides[get_db] = lambda: db
    admin = await db.get(User, '1'); admin.role = UserRole.platform_admin
    admin.utr_rating = Decimal('3.40')
    stats = UserUtrRecord(user_id='1', matches_played=1, wins=0, losses=1, world_rank=329791, age_group='22–29')
    db.add(stats); await db.commit()
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://isolated') as client:
        headers = {'Authorization':'Bearer '+create_access_token('1')}
        data = (await client.get('/users/me/utr-record', headers=headers)).json()
        assert {key:data[key] for key in ('rating','matches_played','wins','losses','world_rank','age_group')} == dict(rating=3.4,matches_played=1,wins=0,losses=1,world_rank=329791,age_group='22–29')
        admin.utr_rating = Decimal('0.00'); await db.commit()
        data = (await client.get('/users/me/utr-record', headers=headers)).json()
        assert data['rating'] is None and data['wins'] == 0
        stats.wins = None; stats.world_rank = None; await db.commit()
        data = (await client.get('/users/me/utr-record', headers=headers)).json()
        assert data['wins'] is None and data['world_rank'] is None
        assert data['matches_played'] == 1


@pytest.mark.asyncio
async def test_source_payload_import_reuses_wechat_primary_key_and_preserves_ntrp(db):
    from sqlalchemy import select, func
    from app.services.utr_records import import_utr_snapshot
    user = await db.get(User, '1'); original_ntrp = user.ntrp_level
    payload = {'label':'Ages 30 & Over','lose':'0','played':'1','rank':'121029','rating':'3.59','won':'1'}
    row = await import_utr_snapshot(db, user.id, payload); await db.commit()
    assert row.user_id == user.id
    assert user.utr_rating == Decimal('3.59') and user.ntrp_level == original_ntrp
    assert (row.matches_played,row.wins,row.losses,row.world_rank,row.age_group) == (1,1,0,121029,'Ages 30 & Over')
    # Re-importing updates the same primary key, without adding a second record.
    payload['rating'] = '3.60'; payload['rank'] = '120000'
    row2 = await import_utr_snapshot(db, user.id, payload); await db.commit()
    assert row2.user_id == row.user_id and user.utr_rating == Decimal('3.60') and row2.world_rank == 120000
    assert await db.scalar(select(func.count()).select_from(UserUtrRecord).where(UserUtrRecord.user_id == user.id)) == 1
    # An explicitly empty full snapshot stays empty, rather than inventing zero.
    await import_utr_snapshot(db, user.id, dict.fromkeys(payload)); await db.commit()
    assert user.utr_rating is None and row2.world_rank is None and row2.losses is None
    assert user.ntrp_level == original_ntrp


def test_invalid_source_payloads_cannot_silently_replace_values():
    from app.services.utr_records import parse_utr_snapshot
    payload = {'label':'Ages 30 & Over','lose':'0','played':'1','rank':'121029','rating':'3.59','won':'1'}
    for field,value in [('played','1.5'),('won',True),('lose','-1'),('rank','0'),('rating','NaN'),('rating','3.591'),('label','x'*33)]:
        with pytest.raises(ValueError): parse_utr_snapshot(dict(payload,**{field:value}))
    with pytest.raises(ValueError): parse_utr_snapshot({'rating':'3.59'})
    empty = parse_utr_snapshot(dict.fromkeys(payload,''))
    assert empty.rating is None and empty.wins is None and empty.age_group is None


@pytest.mark.parametrize(("overview", "rank", "rank_label"), [
    (None, None, None),
    ({"sports": []}, None, None),
    ({"sports": [{"sportKey": "tennis"}]}, None, None),
    ({"sports": [{"sportKey": "tennis", "rank": None}]}, None, None),
    ({"sports": [{
        "sportKey": "tennis", "matches": {"played": 3, "won": 0, "lost": 3},
        "rank": {"value": 100, "label": "World Activity Rank: Ages 22-29"},
    }]}, 100, "World Activity Rank: Ages 22-29"),
])
@pytest.mark.parametrize(("official_rating", "rating", "rating_range"), [
    (3.17, 3.17, None),
    (0.0, None, "1.0–3.0"),
    (None, None, "1.0–3.0"),
])
def test_live_profile_counts_results_instead_of_activity_matches(
    monkeypatch, overview, rank, rank_label, official_rating, rating, rating_range,
):
    from app.services.utr_website.client import UTR

    upstream = {
        "/v1/player/{player_id}/profile": {
            "myUtrSingles": official_rating,
            "utrRange": {"minUtr": 1.0, "maxUtr": 3.0},
            "resultCountsSingles": [{"key": 2026, "value": 5}],
            "resultCountsDoubles": [{"key": 2025, "value": 2}],
        },
        "/v4/player/{player_id}/results?year=2026&sportTypeId=1&type=s": {"wins": 1, "losses": 4},
        "/v4/player/{player_id}/results?year=2025&sportTypeId=1&type=d": {"wins": 2, "losses": 0},
        "/stats/volumetric/v1/Player/{player_id}/overview": {"data": overview},
    }
    with UTR() as client:
        client._account = {"player_id": 1, "member_id": 2}
        monkeypatch.setattr(client, "_read_player", upstream.__getitem__)
        assert client.get_profile() == {
            "player_id": 1, "member_id": 2, "rating": rating, "rating_range": rating_range,
            "played": 7, "won": 3, "lost": 4,
            "activity_rank": rank, "activity_rank_label": rank_label,
        }


def test_public_player_name_requires_matching_profile(monkeypatch):
    from requests import Response
    from app.services.utr_website.client import UTR

    def profile(_client, method, _origin, path, *, authenticated):
        assert method == "GET" and not authenticated
        assert path.startswith("/v1/player/")
        response = Response()
        response.status_code = 200
        response._content = '{"id":123,"firstName":"小明","lastName":"李"}'.encode()
        return response

    monkeypatch.setattr(UTR, "_request", profile)
    with UTR() as client:
        assert client.get_public_player_name(123) == "XIAOMING LI"
        assert client.get_public_player_name(456) is None


@pytest.mark.asyncio
async def test_missing_utr_names_can_be_filled_independently(db, monkeypatch):
    from app.services.utr_accounts import fill_player_names
    from app.services.utr_website.client import UTR, UTRError

    def profile(_client, player_id):
        if player_id == 456:
            raise UTRError("UTR unavailable")
        return "XIAOMING LI"

    monkeypatch.setattr(UTR, "get_public_player_name", profile)
    db.add_all([
        UtrConnection(user_id="1", player_id="123", member_id="10", cookies=b"one"),
        UtrConnection(user_id="2", player_id="456", member_id="20", cookies=b"two"),
    ])
    await db.commit()
    assert await fill_player_names(db, {"1": "123", "2": "456"}) == {"1": "XIAOMING LI"}
    assert (await db.get(UtrConnection, "1")).player_name == "XIAOMING LI"
    assert (await db.get(UtrConnection, "2")).player_name is None


@pytest.mark.parametrize(("utr_range", "rating_range"), [
    ({"minUtr": 1.0, "maxUtr": 3.0}, "1.0–3.0"),
    ({"minUtr": 2.25, "maxUtr": 4.0}, "2.25–4.0"),
    (None, None),
    ({"minUtr": 3.0, "maxUtr": 1.0}, None),
])
def test_new_utr_profile_can_sync_zero_matches_without_activity_overview(monkeypatch, utr_range, rating_range):
    from app.services.utr_website.client import UTR

    upstream = {
        "/v1/player/{player_id}/profile": {
            "myUtrSingles": 0.0, "resultCountsSingles": [], "resultCountsDoubles": [],
            "utrRange": utr_range,
        },
        "/stats/volumetric/v1/Player/{player_id}/overview": {"data": None},
    }
    with UTR() as client:
        client._account = {"player_id": 1, "member_id": 2}
        monkeypatch.setattr(client, "_read_player", upstream.__getitem__)
        result = client.get_profile()
    assert (result["rating"], result["played"], result["won"], result["lost"]) == (None, 0, 0, 0)
    assert result["rating_range"] == rating_range
    assert result["activity_rank"] is None and result["activity_rank_label"] is None
