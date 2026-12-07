"""Typed tournament configuration and commands; all datetimes are UTC-naive internally."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, Field, ConfigDict, model_validator, field_validator


def utc(value: datetime) -> datetime:
    return (
        value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    )


class TournamentConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    format: Literal["knockout", "round_robin", "groups_knockout", "gold_silver"] = "knockout"
    discipline: Literal["singles", "doubles", "mixed"] = "singles"
    pairing: Literal["random", "fixed"] | None = None
    group_count: int = Field(1, ge=1, le=16)
    courts: list[str] = Field(
        default_factory=lambda: ["1号场地"], min_length=1, max_length=16
    )
    match_minutes: int = Field(30, ge=5, le=300)
    third_place: bool = False
    overall_final: bool = False
    allow_draw: bool = False
    max_parallel: int | None = Field(None, ge=1, le=16)
    qualifiers_per_group: int = Field(2, ge=1, le=8)
    approval_required: bool = False
    checkin_required: bool = False
    waitlist_enabled: bool = False
    ungrouped_display: bool = False

    @model_validator(mode="after")
    def consistent(self):
        if self.discipline != "singles" and self.pairing is None:
            raise ValueError("双打和混双必须选择搭档方式")
        if self.discipline == "singles":
            self.pairing = None
        self.courts = [s.strip() for s in self.courts]
        if any(not s or len(s) > 64 for s in self.courts) or len(
            set(self.courts)
        ) != len(self.courts):
            raise ValueError("场地名称必须非空且不重复（最多64字）")
        if self.format in ("knockout", "gold_silver") and self.allow_draw:
            raise ValueError("淘汰赛不能允许平局")
        if self.format == "gold_silver" and (self.discipline != "singles" or self.group_count != 1):
            raise ValueError("金银组淘汰赛只支持单打，金银组按首轮结果生成")
        if self.overall_final and self.format != "gold_silver":
            raise ValueError("只有金银组淘汰赛可以增加总决赛")
        if self.format == "groups_knockout" and self.group_count < 2:
            raise ValueError("循环接淘汰至少需要两个小组")
        return self


class TournamentPrize(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=64)
    description: str = Field("", max_length=2000)

    @field_validator("name", "description")
    @classmethod
    def strip_text(cls, value):
        value = value.strip()
        return value

    @model_validator(mode="after")
    def named(self):
        if not self.name:
            raise ValueError("请填写奖项名称")
        return self


class TournamentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    club_id: int | None = Field(None, ge=1)
    city: str | None = Field(None, min_length=1, max_length=64)
    latitude: float | None = Field(None, ge=-90, le=90)
    longitude: float | None = Field(None, ge=-180, le=180)
    title: str = Field(min_length=1, max_length=256)
    description: str | None = None
    sport_type: str = "网球"
    utr_certified: bool | None = None
    level_required: str | None = Field(None, max_length=32)
    start_time: datetime
    end_time: datetime
    venue_id: int | None = None
    lock_venue: bool = False
    max_participants: int = Field(..., ge=2, le=128)
    payment_method: Literal["offline", "online"] = "online"
    entry_fee: Decimal = Field(Decimal("0"), ge=0, max_digits=10, decimal_places=2)
    images: list[str] = Field(default_factory=list, max_length=6)
    cover_image: str | None = None
    prizes: list[TournamentPrize] = Field(default_factory=list, max_length=20)
    address: str = Field("", max_length=256)
    location_name: str = Field("", max_length=256)
    contact_name: str = Field("", max_length=64)
    contact_phone: str = Field("", max_length=20)
    auto_title: bool = False
    config: TournamentConfig = Field(default_factory=TournamentConfig)
    registration_deadline: datetime | None = None
    cancellation_deadline: datetime | None = None

    @field_validator(
        "start_time", "end_time", "registration_deadline", "cancellation_deadline"
    )
    @classmethod
    def normalize(cls, value):
        return utc(value) if value else value

    @model_validator(mode="after")
    def validate_event(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("比赛地点经纬度须同时填写")
        self.title = self.title.strip()
        self.address = self.address.strip()
        if not self.title:
            raise ValueError("请填写比赛名称")
        if not self.address and not self.venue_id:
            raise ValueError("请填写比赛地点或关联场地")
        if self.end_time <= self.start_time:
            raise ValueError("结束时间必须晚于开始时间")
        self.registration_deadline = self.registration_deadline or self.start_time
        self.cancellation_deadline = (
            self.cancellation_deadline or self.start_time - timedelta(hours=1)
        )
        if (
            self.registration_deadline > self.start_time
            or self.cancellation_deadline > self.start_time
        ):
            raise ValueError("截止时间不能晚于开赛时间")
        if self.config:
            if self.config.format == "gold_silver" and self.max_participants != 8:
                raise ValueError("金银组淘汰赛固定 8 人参赛")
            teams = self.max_participants
            if self.config.discipline != "singles":
                if teams % 2:
                    raise ValueError("双打人数必须是偶数")
                teams //= 2
            if teams // self.config.group_count < 2:
                raise ValueError("每组至少需要两队")
            if (
                self.config.format == "groups_knockout"
                and teams // self.config.group_count < self.config.qualifiers_per_group
            ):
                raise ValueError("晋级队数不能超过每组队伍数")
        return self


    @field_validator("level_required")
    @classmethod
    def normalize_level(cls, value):
        from app.services.ntrp import normalize_requirement
        return normalize_requirement(value)

    @field_validator("city")
    @classmethod
    def normalized_city(cls, value):
        if value is None: return None
        value=value.strip()
        if not value: raise ValueError("请选择活动所在城市")
        return value


class RegistrationCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    utr_consent: bool = False
    requested_group: int = Field(0, ge=0, le=16)
    gender: Literal["male", "female"] | None = None
    entry_team_id: int | None = Field(None, ge=1)
    entry_seat: int | None = Field(None, ge=1, le=2)


class ReasonCommand(BaseModel):
    reason: str = Field(min_length=1, max_length=256)


class ReviewCommand(ReasonCommand):
    approved: bool


class DrawCommand(BaseModel):
    archive_results: bool = False
    publish: bool = False
    expected_version: int = Field(0, ge=0)
    idempotency_key: str = Field(min_length=8, max_length=64)
    reason: str = Field("", max_length=256)
    stage: Literal["initial", "knockout"] = "initial"


class VersionCommand(BaseModel):
    expected_version: int = Field(ge=1)


class ResultCommand(VersionCommand):
    winner_id: int | None = None
    score: str = Field("", max_length=128)
    utr_tiebreaks: dict[int, int] = Field(default_factory=dict, max_length=3)
    is_draw: bool = False
    walkover: bool = False
    reason: str = Field("", max_length=256)


class UtrSubmitCommand(VersionCommand):
    draft_token: str = Field(pattern=r"^[a-f0-9]{64}$")


class ScheduleCommand(VersionCommand):
    court: str
    start_time: datetime

    @field_validator("start_time")
    @classmethod
    def normalize(cls, value):
        return utc(value)


class TieCommand(VersionCommand, ReasonCommand):
    group_no: int = Field(ge=1)
    team_ids: list[int] = Field(min_length=2)


class DrawSeat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    group_no: int = Field(ge=1, le=16)
    position: int = Field(ge=0, le=255)
    team_id: int | None = Field(None, ge=1)


class DrawAdjustCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=8, max_length=64)
    reason: str = Field(min_length=1, max_length=256)
    positions: list[DrawSeat] = Field(min_length=2, max_length=256)

    @field_validator("reason")
    @classmethod
    def meaningful_reason(cls, value):
        if not value.strip():
            raise ValueError("请填写调整原因")
        return value.strip()
