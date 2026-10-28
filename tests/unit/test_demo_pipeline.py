"""One city through search, AI reading, merge, scoring, query expansion and the report, all offline (fake providers)."""

import json
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest

from tests.pipeline_builders import NOW, TODAY, event
from tg_pipeline.demo.cli import main
from tg_pipeline.demo.config import DemoConfig
from tg_pipeline.demo.kit import Kit
from tg_pipeline.demo.pipeline import run_city
from tg_pipeline.demo.report import dropped_of, next_date, rows_of, summarize, write_report
from tg_pipeline.domain.enums import Flow
from tg_pipeline.domain.models import EventOccurrence, SourceRef
from tg_pipeline.llm.bedrock_responses import BedrockResponsesClient
from tg_pipeline.pipelines.common.budget import Budget
from tg_pipeline.pipelines.common.extractor import Extraction, ExtractionContext, ExtractionStats, Extractor
from tg_pipeline.pipelines.geocoder import LiveGeocoder
from tg_pipeline.providers.base import ProviderCall, SearchHit, SearchProvider, SearchQuery, SearchResult
from tg_pipeline.providers.registry import Built


class FakeSearch:
    """Answers every query with one page whose text is the query itself."""

    flows = frozenset({Flow.EVENT})

    def __init__(self, name: str, *, google_derived: bool = False) -> None:
        self.name = name
        self.google_derived = google_derived
        self.asked: list[str] = []

    async def search(self, query: SearchQuery) -> SearchResult:
        self.asked.append(query.text)
        call = ProviderCall(
            provider=self.name, endpoint="search", units=1, cost_usd=0, latency_ms=1, status="ok", at=NOW
        )
        hit = SearchHit(url=f"https://src.test/{len(self.asked)}", content=query.text)
        return SearchResult(provider=self.name, hits=[hit], call=call, requested=10)


class FakeReader:
    """Finds "Queer Night" on pages about queer nights and "Drag Night" everywhere else."""

    async def extract(self, hits: list[SearchHit], ctx: ExtractionContext) -> Extraction:
        name = "Queer Night" if "queer night" in (hits[0].content or "") else "Drag Night"
        draft = event(name).model_copy(
            update={"sources": [SourceRef(url=hits[0].url, provider=ctx.provider, retrieved_at=NOW)]}
        )
        return Extraction(events=[draft], stats=ExtractionStats(pages_sent=len(hits)))


@dataclass
class Answer:
    arguments: dict[str, object]


class FakeModel:
    """Writes one new query and one the first pass already asked."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def call_function(self, **request: object) -> Answer:
        self.prompts.append(str(request["prompt"]))
        queries = [
            {"axis": "rewording", "query": "queer night Testville", "language": "en"},
            {"axis": "rewording", "query": "drag shows in Testville", "language": "en"},
        ]
        return Answer({"queries": queries})


def _config(min_candidates: int, **expansion: object) -> DemoConfig:
    return DemoConfig.model_validate(
        {
            "run": {"country": "ZZ", "country_name": "Testland", "event_pictures": False},
            "cities": [{"name": "Testville", "timezone": "Etc/UTC", "lat": 10.0, "lng": 20.0}],
            "expansion": {"min_candidates": min_candidates, "axes": ["rewording"], **expansion},
        }
    )


def _kit(*providers: FakeSearch, model: FakeModel | None = None) -> Kit:
    return Kit(
        providers=Built(search=[cast(SearchProvider, p) for p in providers], venue=[], skipped={}),
        model=cast(BedrockResponsesClient, model or FakeModel()),
        reader=cast(Extractor, FakeReader()),
        geocoder=LiveGeocoder(None, 15.0),
        pictures=None,
        budget=Budget(1.0),
        keep_google_details=False,
    )


async def test_a_thin_city_gets_a_second_pass_of_new_queries_only() -> None:
    exa = FakeSearch("exa")
    config = _config(min_candidates=5)

    result = await run_city(_kit(exa), config, config.cities[0], TODAY)

    assert result.problem is None
    assert [question.text for question in result.expansion] == ["queer night Testville"]
    assert len(exa.asked) == 13 + 1  # the standard plan, then the one query that was really new
    assert {candidate.draft.name for candidate in result.candidates.candidates} == {"Drag Night", "Queer Night"}
    assert len(result.from_expansion) == 1


async def test_always_expands_a_city_that_found_enough_and_asks_for_local_and_social_queries() -> None:
    model = FakeModel()
    config = _config(min_candidates=1, always=True, languages=["th"], platforms=["Instagram", "Facebook"])

    result = await run_city(_kit(FakeSearch("exa"), model=model), config, config.cities[0], TODAY)

    assert [question.text for question in result.expansion] == ["queer night Testville"]
    assert "Local languages: th" in model.prompts[0]
    assert "Social platforms: Instagram, Facebook" in model.prompts[0]


async def test_each_candidate_says_whether_and_by_which_query_the_expansion_found_it() -> None:
    config = _config(min_candidates=5)
    result = await run_city(_kit(FakeSearch("exa")), config, config.cities[0], TODAY)

    rows = {row.name: row for row in rows_of([result], TODAY)}

    assert (rows["Queer Night"].expansion, rows["Queer Night"].expansion_queries) == ("new", ["queer night Testville"])
    assert (rows["Drag Night"].expansion, rows["Drag Night"].expansion_queries) == ("", [])
    assert "queer night Testville [expansion]" in rows["Queer Night"].details["found by queries"]


async def test_a_city_with_enough_candidates_is_not_expanded() -> None:
    exa = FakeSearch("exa")
    config = _config(min_candidates=1)

    result = await run_city(_kit(exa), config, config.cities[0], TODAY)

    assert result.expansion == []
    assert len(exa.asked) == 13


async def test_a_city_without_coordinates_or_geocoder_is_reported_and_skipped() -> None:
    exa = FakeSearch("exa")
    config = _config(min_candidates=0)
    request = config.cities[0].model_copy(update={"lat": None, "lng": None})

    result = await run_city(_kit(exa), config, request, TODAY)

    assert result.problem is not None
    assert "NOMINATIM_USER_AGENT" in result.problem
    assert exa.asked == []  # nothing is called for a city that cannot be placed on the map


async def test_the_report_holds_every_field_of_every_candidate_and_every_rejected_draft(tmp_path: Path) -> None:
    config = _config(min_candidates=0)
    config.run.output_dir = str(tmp_path)
    kit = _kit(FakeSearch("exa"))
    result = await run_city(kit, config, config.cities[0], TODAY)
    kept = result.candidates.candidates[0]
    result.candidates.drop("expired", event("Old Party", days_ahead=-3), ["exa"], kept.scored)

    folder = write_report(
        config, summarize(config, kit, [result], NOW), rows_of([result], TODAY), NOW, dropped_of([result], TODAY)
    )

    assert {path.name for path in folder.iterdir()} == {"report.html", "candidates.csv", "candidates.json", "run.json"}
    record = json.loads((folder / "candidates.json").read_text(encoding="utf-8"))[0]
    assert record["event"]["name"] == "Drag Night"
    assert record["event"]["links"]["official"] == "https://rainbow-bar.example/drag"
    assert "official page" in (folder / "candidates.csv").read_text(encoding="utf-8-sig").splitlines()[0]
    page = (folder / "report.html").read_text(encoding="utf-8")
    assert "<details>" in page
    assert page.count('<table class="paged">') == 2  # candidates and rejected get page controls
    assert "Seed queries" in page
    assert "AI reader" not in page
    assert "<td>Errors</td>" not in page
    assert "gay events in Testville this month" in page
    assert "Rejected (1)" in page
    assert "Old Party" in page
    assert "Old Party" not in (folder / "candidates.csv").read_text(encoding="utf-8-sig")
    summary = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    assert summary["status"] == "succeeded"
    assert summary["rejected"] == {"expired": 1}


def test_the_date_shown_is_the_next_one_not_one_already_over() -> None:
    draft = event(start=TODAY - timedelta(days=30)).model_copy(
        update={
            "occurrences": [
                EventOccurrence(start_date=TODAY - timedelta(days=30)),
                EventOccurrence(start_date=TODAY + timedelta(days=5)),
            ]
        }
    )

    assert next_date(draft, TODAY) == f"{TODAY + timedelta(days=5)} (+1 more)"


async def test_drafts_from_google_lose_their_quotes_before_they_are_kept() -> None:
    exa, google = FakeSearch("exa"), FakeSearch("serpapi_events", google_derived=True)
    config = _config(min_candidates=0)

    result = await run_city(_kit(exa, google), config, config.cities[0], TODAY)

    assert result.found is not None
    kept = result.found.batch.events
    assert any(provider == "exa" and draft.lgbtq and draft.lgbtq.evidence for provider, draft in kept)
    assert all(not (draft.lgbtq and draft.lgbtq.evidence) for provider, draft in kept if provider == "serpapi_events")


def test_a_dry_run_without_any_key_calls_nothing_and_lists_why_each_provider_is_skipped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["discover", "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "EXA_API_KEY is not set" in out
    assert "add serpapi_events to ACCEPTED_TERMS" in out
    assert "Worst case for the whole run" in out


def test_a_planned_command_says_so_and_does_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["monitor"]) == 2
    assert "extension point, not built" in capsys.readouterr().out
