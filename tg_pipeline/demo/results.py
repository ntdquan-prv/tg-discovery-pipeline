"""The state a run accumulates for each city: drafts found, which query led to each page, and the outcome."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field

from tg_pipeline.domain.models import EventDraft, VenueDraft
from tg_pipeline.pipelines.common.queries import PlannedQuery
from tg_pipeline.pipelines.discovery import CityBatch, PreparedCity, Timing

ERROR_TEXT_CHARS = 200


@dataclass(slots=True)
class Found:
    """Every draft the providers and the AI reader produced for one city, and how the reading went."""

    batch: CityBatch  # the drafts, tagged with the provider that found them, plus call counts and timings
    reading: Counter[str] = field(default_factory=Counter[str])  # what the AI reader kept and dropped
    # Which queries led to each page: page URL -> {(query id, query text)}. Expansion query ids start with "x".
    asked_by: dict[str, set[tuple[str, str]]] = field(default_factory=dict[str, set[tuple[str, str]]])

    def note_origin(self, question: PlannedQuery, drafts: Sequence[EventDraft | VenueDraft]) -> None:
        """Remember that ``question`` led to the pages these drafts cite."""
        for draft in drafts:
            for source in draft.sources:
                self.asked_by.setdefault(source.url, set()).add((question.id, question.text))

    def questions_behind(self, draft: EventDraft | VenueDraft) -> set[tuple[str, str]]:
        """The queries that led to any page a (merged) draft cites."""
        return {question for source in draft.sources for question in self.asked_by.get(source.url, set())}

    def add(self, more: "Found") -> None:
        """Fold a second pass into this one."""
        mine, theirs = self.batch, more.batch
        mine.venues.extend(theirs.venues)
        mine.events.extend(theirs.events)
        mine.stats.calls += theirs.stats.calls
        mine.stats.failed_calls += theirs.stats.failed_calls
        mine.stats.stopped_by_budget = mine.stats.stopped_by_budget or theirs.stats.stopped_by_budget
        mine.stats.errors.update(theirs.stats.errors)
        mine.stats.drafts_by_provider.update(theirs.stats.drafts_by_provider)
        for kind, timing in theirs.stats.timings.items():
            total = mine.stats.timings.setdefault(kind, Timing())
            total.calls += timing.calls
            total.total_s += timing.total_s
            total.slowest_s = max(total.slowest_s, timing.slowest_s)
        self.reading.update(more.reading)
        for url, questions in more.asked_by.items():
            self.asked_by.setdefault(url, set()).update(questions)


@dataclass(slots=True)
class CityResult:
    """The outcome of one city: what was asked, what was found, what was kept."""

    name: str
    found: Found | None = None
    candidates: PreparedCity = field(default_factory=PreparedCity)
    questions: list[PlannedQuery] = field(default_factory=list[PlannedQuery])  # the standard queries asked
    expansion: list[PlannedQuery] = field(default_factory=list[PlannedQuery])  # the extra queries, if any
    from_expansion: set[str] = field(default_factory=set[str])  # fingerprints only the second pass found
    problem: str | None = None  # why the city could not be searched
    seconds: float = 0.0


def record_failure(batch: CityBatch, what: str, error: Exception) -> None:
    """Count a failed call and keep its message; one failure never stops the other calls of the run."""
    batch.stats.failed_calls += 1
    batch.stats.errors[f"{what}: {error}"[:ERROR_TEXT_CHARS]] += 1
