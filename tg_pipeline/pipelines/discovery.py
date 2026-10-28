"""The cities a run covers, and how what the providers found becomes candidates.

The network side (asking providers, extracting) lives in ``tg_pipeline.demo.pipeline``; everything here is
deterministic: group the drafts of one city by identity, merge each group, score it, drop the junk. In the production
service the same functions feed the Postgres store; the service's request model and run executor are not included.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator

from tg_pipeline.domain.enums import Flow
from tg_pipeline.domain.fingerprint import event_fingerprint, venue_fingerprint
from tg_pipeline.domain.geo import BoundingBox
from tg_pipeline.domain.models import EventDraft, VenueDraft
from tg_pipeline.pipelines.common.merge import (
    Entry,
    EventEntry,
    event_content_hash,
    group_events,
    group_venues,
    merge_event,
    merge_venue,
    venue_content_hash,
)
from tg_pipeline.pipelines.common.scoring import Scored, score_event, score_venue


class AreaError(ValueError):
    """A city cannot be placed on the map, so there is nowhere to search."""


class CityRequest(BaseModel):
    """A city to search. TravelGay knows its time zone and id; coordinates spare a lookup."""

    name: str = Field(min_length=1, max_length=120)
    timezone: str = Field(description="IANA time zone of the city, for example America/New_York.")
    tg_city_id: int | None = Field(default=None, description="The city's id in TravelGay, echoed back on candidates.")
    lat: float | None = Field(default=None, ge=-90, le=90, description="City centre; looked up when left out.")
    lng: float | None = Field(default=None, ge=-180, le=180)

    @field_validator("timezone")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            msg = f"unknown time zone {value!r}; use an IANA name such as America/New_York"
            raise ValueError(msg) from error
        return value


@dataclass(frozen=True, slots=True)
class CityTarget:
    """A city with the area to search."""

    name: str
    country: str
    country_name: str
    timezone: str
    area: BoundingBox
    tg_city_id: int | None = None

    @property
    def scope(self) -> str:
        """Pairs every identity key with the country and city, so same-name places in other cities never merge."""
        return f"{self.country}|{self.name.casefold()}"


@dataclass(slots=True)
class Timing:
    """The calls of one kind in a city: how many, how long they took together and the slowest one."""

    calls: int = 0
    total_s: float = 0.0  # the calls overlap, so this can be more than the time the city took
    slowest_s: float = 0.0

    def add(self, seconds: float) -> None:
        self.calls += 1
        self.total_s += seconds
        self.slowest_s = max(self.slowest_s, seconds)


@dataclass(slots=True)
class CollectStats:
    calls: int = 0
    failed_calls: int = 0
    stopped_by_budget: bool = False
    errors: Counter[str] = field(default_factory=Counter[str])
    drafts_by_provider: Counter[str] = field(default_factory=Counter[str])
    timings: dict[str, Timing] = field(default_factory=dict[str, Timing])

    def note(self, kind: str, seconds: float) -> None:
        """Record one call of ``kind`` (``search:exa``, ``extract``, ``pictures``...) and how long it took."""
        self.timings.setdefault(kind, Timing()).add(seconds)

    def busy(self) -> dict[str, dict[str, float]]:
        """Calls, total and slowest seconds per kind, the kind that took longest first."""
        ranked = sorted(self.timings.items(), key=lambda item: -item[1].total_s)
        return {
            kind: {"calls": timing.calls, "total_s": round(timing.total_s, 1), "slowest_s": round(timing.slowest_s, 1)}
            for kind, timing in ranked
        }


@dataclass(slots=True)
class CityBatch:
    """Everything the providers found for one city, one draft per provider and mention."""

    city: CityTarget
    venues: list[Entry] = field(default_factory=list[Entry])
    events: list[EventEntry] = field(default_factory=list[EventEntry])
    stats: CollectStats = field(default_factory=CollectStats)


class Geocoder(Protocol):
    """Where a city is. ``pipelines/geocoder.py`` uses the config's coordinates, else OpenStreetMap's Nominatim."""

    async def locate(self, request: CityRequest, country: str) -> BoundingBox | None:
        """The search area of a city, or ``None`` when it cannot be found."""
        ...


@dataclass(frozen=True, slots=True)
class Prepared:
    """A merged, scored candidate ready to be stored."""

    flow: Flow
    fingerprint: str
    draft: VenueDraft | EventDraft
    providers: list[str]
    scored: Scored
    content_hash: str


@dataclass(frozen=True, slots=True)
class Dropped:
    """A merged draft the city did not keep, and why, so a report can show what was thrown away."""

    reason: str
    draft: VenueDraft | EventDraft
    providers: list[str]
    scored: Scored


@dataclass(slots=True)
class PreparedCity:
    candidates: list[Prepared] = field(default_factory=list[Prepared])
    rejected: Counter[str] = field(default_factory=Counter[str])  # junk dropped, by reason
    dropped: list[Dropped] = field(default_factory=list[Dropped])  # the same junk, one entry per draft

    def drop(self, reason: str, draft: VenueDraft | EventDraft, providers: list[str], scored: Scored) -> None:
        self.rejected[reason] += 1
        self.dropped.append(Dropped(reason, draft, providers, scored))


def prepare_venues(batch: CityBatch) -> PreparedCity:
    """Merge the venue drafts of a city by identity and keep the ones worth a human's time."""
    result = PreparedCity()
    seen: set[str] = set()
    for group in group_venues(batch.venues, batch.city.scope):
        draft = merge_venue(group)
        providers = sorted({provider for provider, _ in group})
        scored = score_venue(draft, providers, area=batch.city.area)
        if scored.decision == "reject":
            result.drop(scored.reason or "rejected", draft, providers, scored)
            continue
        fingerprint = venue_fingerprint(draft, batch.city.scope)
        if fingerprint in seen:
            result.drop("duplicate", draft, providers, scored)
            continue
        seen.add(fingerprint)
        result.candidates.append(Prepared(Flow.VENUE, fingerprint, draft, providers, scored, venue_content_hash(draft)))
    return result


def prepare_events(batch: CityBatch, *, today: date, window_days: int) -> PreparedCity:
    """Merge the event drafts of a city by identity and keep the ones worth a human's time."""
    result = PreparedCity()
    seen: set[str] = set()
    for group in group_events(batch.events, batch.city.scope):
        draft = merge_event(group)
        providers = sorted({provider for provider, _ in group})
        scored = score_event(draft, providers, today=today, window_days=window_days, area=batch.city.area)
        if scored.decision == "reject":
            result.drop(scored.reason or "rejected", draft, providers, scored)
            continue
        fingerprint = event_fingerprint(draft, batch.city.scope)
        if fingerprint in seen:
            result.drop("duplicate", draft, providers, scored)
            continue
        seen.add(fingerprint)
        result.candidates.append(Prepared(Flow.EVENT, fingerprint, draft, providers, scored, event_content_hash(draft)))
    return result
