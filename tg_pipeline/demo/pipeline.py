"""The discovery run for one city, step by step. Start reading at ``run_city``.

Stages, as on the architecture diagram:

    1. Locate          the city's search area (coordinates from the config, else OpenStreetMap Nominatim)
    2. Query plan      the standard queries: 13 for events, 3 per venue type for venues (pipelines/common/queries.py)
    3. Collect         every provider gets every query, in parallel under a concurrency cap:
                         - search providers (Exa, SerpApi Google results) return pages; the AI reader turns them into
                           drafts and every quote is checked against the page text (pipelines/common/extractor.py);
                         - map providers (SerpApi Google Maps, OpenStreetMap) return structured venues, no AI involved.
    4. Merge + score   drafts about the same event or venue are merged, scored and filtered (pipelines/discovery.py)
    5. Expand          a thin result gets a second pass of model-written queries, then a fresh merge (expansion.py)

Failure policy: a provider error is counted and the run continues with the others; a refused budget reservation
stops further calls for the city; a city that cannot be located is reported and skipped.
"""

import asyncio
import time
from collections.abc import Awaitable, Sequence
from datetime import UTC, date, datetime

from tg_pipeline.demo.config import DemoConfig
from tg_pipeline.demo.expansion import expand_queries, expansion_reason
from tg_pipeline.demo.kit import Kit
from tg_pipeline.demo.results import CityResult, Found, record_failure
from tg_pipeline.domain.enums import Flow
from tg_pipeline.pipelines.common.extractor import ExtractionContext
from tg_pipeline.pipelines.common.queries import PlannedQuery, build_event_plan, build_venue_plan
from tg_pipeline.pipelines.discovery import (
    AreaError,
    CityBatch,
    CityRequest,
    CityTarget,
    PreparedCity,
    prepare_events,
    prepare_venues,
)
from tg_pipeline.providers.base import (
    BudgetExceededError,
    ProviderError,
    SearchProvider,
    SearchQuery,
    VenueProvider,
    VenueQuery,
)

PAGES_PER_SEARCH = 10  # results asked of each search provider per query (Exa's base price covers ten)
VENUES_PER_LOOKUP = 20  # places asked of each map provider per query (one page of Google Maps)
PARALLEL_CALLS = 8  # provider calls in flight at once; each provider also keeps its own rate limit
# OpenStreetMap ignores the query text: it is asked once per city for every place tagged LGBTQ+ in the area.
WHOLE_AREA = PlannedQuery("area", "every place tagged LGBTQ+ in the area", "*", Flow.VENUE, None)


async def run_city(kit: Kit, config: DemoConfig, request: CityRequest, today: date) -> CityResult:
    """Locate the city, ask the queries, read the pages, merge and score; ask again if the result is thin."""
    started = time.perf_counter()
    result = CityResult(request.name)

    # 1. Locate: the square search area around the city centre.
    city = await locate(kit, config, request, result)
    if city is None:
        return result

    # 2. Query plan: the standard queries, the same ones the production service asks.
    questions = result.questions = build_queries(config, city.name, today)
    print(f"  {city.name}: asking {len(questions)} queries")
    show_questions(questions)

    # 3. Collect: every provider gets every query; the AI reader turns pages into drafts.
    found = await search_and_read(kit, config, city, questions, today, first_pass=True)

    # 4. Merge + score: drafts about the same event or venue become one candidate; junk is dropped with a reason.
    candidates = merge_and_score(config, found, today)
    print(f"  {city.name}: {len(candidates.candidates)} candidates after the first pass")

    # 5. Expand: a thin city (or every city, with --expand) gets a second pass of model-written queries (other
    #    wordings, the local language, social platforms...), then everything found is merged again.
    why = expansion_reason(config, kit, found, candidates)
    if why:
        result.expansion = await expand_queries(kit, config, city, questions, candidates, found)
        if result.expansion:
            print(f"  {city.name}: {why}, asking {len(result.expansion)} more queries")
            show_questions(result.expansion)
            before = {candidate.fingerprint for candidate in candidates.candidates}
            found.add(await search_and_read(kit, config, city, result.expansion, today, first_pass=False))
            candidates = merge_and_score(config, found, today)
            result.from_expansion = {candidate.fingerprint for candidate in candidates.candidates} - before
            print(f"  {city.name}: {len(candidates.candidates)} candidates after expansion")

    result.found, result.candidates = found, candidates
    result.seconds = round(time.perf_counter() - started, 1)
    return result


def show_questions(questions: Sequence[PlannedQuery]) -> None:
    """Print the queries as they are asked: id, language, text."""
    for question in questions:
        print(f"      {question.id}  [{question.language}]  {question.text}")


async def locate(kit: Kit, config: DemoConfig, request: CityRequest, result: CityResult) -> CityTarget | None:
    """The city's search area: a square of ``2 * radius_km`` around its centre. ``None`` (and a problem) if unknown."""
    try:
        area = await kit.geocoder.locate(request, config.run.country)
    except (AreaError, ProviderError, ValueError) as error:
        result.problem = str(error)
        return None
    if area is None:
        result.problem = f"no such city in {config.run.country}"
        return None
    return CityTarget(
        name=request.name,
        country=config.run.country.upper(),
        country_name=config.run.country_name,
        timezone=request.timezone,
        area=area,
    )


def build_queries(config: DemoConfig, city: str, today: date) -> list[PlannedQuery]:
    """Events: thirteen fixed queries dated with this month and the next. Venues: three per venue type."""
    if config.flow is Flow.VENUE:
        return build_venue_plan(city=city, country_name=config.run.country_name, venue_types=config.run.venue_types)
    return build_event_plan(
        city=city, country_name=config.run.country_name, today=today, freshness_days=config.run.window_days
    )


async def search_and_read(
    kit: Kit, config: DemoConfig, city: CityTarget, questions: Sequence[PlannedQuery], today: date, *, first_pass: bool
) -> Found:
    """Ask every provider every query, and let the AI read what the search providers return.

    OpenStreetMap ignores the query text (it returns every place tagged LGBTQ+ in the area), so it is asked once per
    city, on the first pass only.
    """
    found = Found(CityBatch(city))
    slots = asyncio.Semaphore(PARALLEL_CALLS)
    search, maps = kit.search_providers(config.flow), kit.map_providers(config.flow)
    calls: list[Awaitable[None]] = []
    for question in questions:
        calls += [_search_then_read(kit, found, provider, question, today, slots) for provider in search]
        calls += [_look_up_places(kit, found, p, question, slots) for p in maps if not p.queryless]
    if first_pass:
        calls += [_look_up_places(kit, found, p, WHOLE_AREA, slots) for p in maps if p.queryless]
    await asyncio.gather(*calls)  # all calls run together, at most PARALLEL_CALLS at a time
    return found


async def _search_then_read(
    kit: Kit, found: Found, provider: SearchProvider, question: PlannedQuery, today: date, slots: asyncio.Semaphore
) -> None:
    """One query to one search provider, then the AI reads the pages it returned."""
    batch, city = found.batch, found.batch.city
    async with slots:
        if batch.stats.stopped_by_budget:
            return
        # Search: the provider returns up to PAGES_PER_SEARCH pages with their text.
        started = time.perf_counter()
        try:
            result = await provider.search(
                SearchQuery(
                    text=question.text,
                    flow=question.flow,
                    country=city.country,
                    city=city.name,
                    language=question.language,
                    max_results=PAGES_PER_SEARCH,
                    freshness_days=question.freshness_days,  # events: only pages published in the last N days
                )
            )
        except BudgetExceededError:
            batch.stats.stopped_by_budget = True  # the next call would go over budget_usd: stop asking
            return
        except Exception as error:  # one failing provider must not lose what the others found
            record_failure(batch, provider.name, error)
            return
        finally:
            batch.stats.note(f"search:{provider.name}", time.perf_counter() - started)
        batch.stats.calls += 1
        if kit.reader is None or not result.hits:
            return

        # AI reader: the model fills one structured record per event or venue on those pages; the code then checks
        # every quote against the page text and drops what it cannot find, and drops any record citing a page it was
        # not given.
        started = time.perf_counter()
        try:
            reading = await kit.reader.extract(
                result.hits,
                ExtractionContext(
                    flow=question.flow,
                    provider=provider.name,
                    city=city.name,
                    country=city.country,
                    timezone=city.timezone,
                    today=today,
                    retrieved_at=datetime.now(UTC),
                ),
            )
        except BudgetExceededError:
            batch.stats.stopped_by_budget = True
            return
        except Exception as error:  # e.g. the model returned broken JSON for this batch
            record_failure(batch, f"{provider.name} extraction", error)
            return
        finally:
            batch.stats.note("read", time.perf_counter() - started)
        stats = reading.stats
        found.reading.update(
            pages_read=stats.pages_sent,
            items_returned=stats.items_returned,
            items_invalid=stats.items_invalid,
            items_citing_no_page=stats.items_ungrounded,
            quotes_not_on_page=stats.quotes_dropped,
        )

        # Pictures: event pages are read for their picture URLs (robots.txt honoured, SSRF-guarded, nothing stored
        # but the URLs). Google-derived results are skipped: their pictures may not be kept.
        events = reading.events
        if kit.pictures is not None and events and not provider.google_derived:
            events = await kit.pictures.attach(events)

        venues = [kit.keep(provider, venue) for venue in reading.venues]
        events = [kit.keep(provider, event) for event in events]
        batch.venues += [(provider.name, venue) for venue in venues]
        batch.events += [(provider.name, event) for event in events]
        batch.stats.drafts_by_provider[provider.name] += len(venues) + len(events)
        found.note_origin(question, [*venues, *events])


async def _look_up_places(
    kit: Kit, found: Found, provider: VenueProvider, question: PlannedQuery, slots: asyncio.Semaphore
) -> None:
    """One lookup on a map provider (Google Maps through SerpApi, or OpenStreetMap): structured venues, no AI."""
    batch, city = found.batch, found.batch.city
    async with slots:
        if batch.stats.stopped_by_budget:
            return
        started = time.perf_counter()
        try:
            result = await provider.find_venues(
                VenueQuery(
                    text=question.text,
                    country=city.country,
                    city=city.name,
                    area=city.area,
                    max_results=VENUES_PER_LOOKUP,
                )
            )
        except BudgetExceededError:
            batch.stats.stopped_by_budget = True
            return
        except Exception as error:
            record_failure(batch, provider.name, error)
            return
        finally:
            batch.stats.note(f"places:{provider.name}", time.perf_counter() - started)
        batch.stats.calls += 1
        venues = [kit.keep(provider, venue) for venue in result.venues]
        batch.venues += [(provider.name, venue) for venue in venues]
        batch.stats.drafts_by_provider[provider.name] += len(venues)
        found.note_origin(question, venues)


def merge_and_score(config: DemoConfig, found: Found, today: date) -> PreparedCity:
    """Group the drafts that describe the same event or venue, merge each group into one record and score it.

    Scoring looks at the dates, the LGBTQ+ evidence, whether the place is inside the search area and how many sources
    agree. Events already over, places outside the area, closed venues and duplicates are dropped with a reason, which
    the report lists in its "Rejected" table.
    """
    if config.flow is Flow.VENUE:
        return prepare_venues(found.batch)
    return prepare_events(found.batch, today=today, window_days=config.run.window_days)
