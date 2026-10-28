"""Query expansion: a second pass of search queries written by the model.

When a city's first pass is thin (fewer than ``[expansion] min_candidates``), the model is given the queries already
asked and the names found so far, and writes new queries along configured axes: other wordings, the local language,
nearby areas, dates and occasions, follow-ups on names found, local listing sites, social platforms.

Safety: the model only proposes query strings. Its answer must validate against ``ExpansionPlan`` (bounded lengths and
count), repeats of queries already asked are dropped, and follow-ups may only use names the first pass found. The new
queries then go through exactly the same providers, extractor, quote checks, merge and scoring as the first pass.

Extension point: the prompt can be seeded with queries mined from Travel Gay's own data (searches that led editors to
listings in the past, local spellings of venue names), which would give the model better starting points than the
generic axes.
"""

from collections.abc import Sequence

from pydantic import BaseModel, Field, ValidationError

from tg_pipeline.demo.config import DemoConfig
from tg_pipeline.demo.kit import Kit
from tg_pipeline.demo.results import Found, record_failure
from tg_pipeline.domain.enums import Flow
from tg_pipeline.domain.models import EventDraft
from tg_pipeline.llm.bedrock_responses import LlmError
from tg_pipeline.llm.schemas import tool_schema
from tg_pipeline.pipelines.common.queries import PlannedQuery
from tg_pipeline.pipelines.discovery import CityTarget, PreparedCity
from tg_pipeline.providers.base import BudgetExceededError, ProviderError

EXPANSION_MAX_OUTPUT_TOKENS = 2048
MAX_NAMES_FOR_FOLLOW_UPS = 15  # names from the first pass the model may build follow-up queries on


class ExpandedQuery(BaseModel):
    axis: str = Field(description="Which of the requested axes this query covers.")
    query: str = Field(min_length=3, max_length=150, description="The search query, as a person would type it.")
    language: str = Field(min_length=2, max_length=8, description="ISO 639-1 code of the query's language.")


class ExpansionPlan(BaseModel):
    """What the model must answer with; anything else fails validation and the expansion is skipped."""

    queries: list[ExpandedQuery] = Field(max_length=20)


EXPANSION_INSTRUCTIONS = (
    "You write web search queries that find LGBTQ+ {what} in one city, to catch what a first set of English "
    "searches missed. Write new queries along the axes you are given: other wordings and slang, the local language, "
    "nearby neighbourhoods and towns, specific dates or occasions, follow-ups on the names already found, local "
    "ticketing or listing sites, and posts on social media. Write local-language queries the way a local would type "
    "them, in the local script. Each query must be different from the ones already asked. Do not invent venue or "
    "organiser names: follow-ups may only use the names given."
)


def expansion_reason(config: DemoConfig, kit: Kit, found: Found, candidates: PreparedCity) -> str:
    """Why this city gets a second pass ("thin result" or "expansion forced"), or "" when it does not.

    A second pass needs expansion turned on, a model to write the queries and budget left. It runs when the city kept
    fewer than ``min_candidates``, or always when ``always`` is set (``--expand``), to evaluate the queries.
    """
    if not config.expansion.enabled or kit.model is None or found.batch.stats.stopped_by_budget:
        return ""
    if len(candidates.candidates) < config.expansion.min_candidates:
        return "thin result"
    return "expansion forced" if config.expansion.always else ""


def _expansion_rules(config: DemoConfig) -> list[str]:
    """The parts of the request that come from the [expansion] settings."""
    rules = [f"Write at most {config.expansion.max_queries} queries.", f"Axes: {'; '.join(config.expansion.axes)}"]
    if config.expansion.languages:
        local = ", ".join(config.expansion.languages)
        rules.append(f"Local languages: {local}. Write at least half of the queries in a local language.")
    if config.expansion.platforms:
        platforms = ", ".join(config.expansion.platforms)
        rules.append(
            f"Social platforms: {platforms}. Write at least one query per platform that names it, the way people "
            "look for posts there, e.g. '<topic> <city> on Instagram' or '<topic> <city> Facebook event'; "
            "these may be in the local language too."
        )
    return rules


async def expand_queries(
    kit: Kit,
    config: DemoConfig,
    city: CityTarget,
    asked: Sequence[PlannedQuery],
    candidates: PreparedCity,
    found: Found,
) -> list[PlannedQuery]:
    """Ask the model for new queries; repeats of queries already asked are dropped. Empty if the model fails."""
    if kit.model is None:  # expansion_reason() already checks this; kept so the function is safe on its own
        return []
    what = "venues" if config.flow is Flow.VENUE else "events"
    names = _names_found(candidates)
    prompt = "\n".join(
        [
            f"City: {city.name}, {city.country_name} ({city.country})",
            f"Looking for: {what}",
            *_expansion_rules(config),
            "Queries already asked:",
            *[f"- {question.text}" for question in asked],
            "Names found so far (for follow-ups):",
            *[f"- {name}" for name in names],
        ]
    )
    try:
        answer = await kit.model.call_function(
            system=EXPANSION_INSTRUCTIONS.format(what=what),
            prompt=prompt,
            tool_name="emit_queries",
            parameters=tool_schema(ExpansionPlan),
            max_output_tokens=EXPANSION_MAX_OUTPUT_TOKENS,
        )
        plan = ExpansionPlan.model_validate(answer.arguments)
    except (LlmError, ProviderError, BudgetExceededError, ValidationError) as error:
        record_failure(found.batch, "query expansion", error)
        return []

    seen = {question.text.casefold() for question in asked}
    fresh: list[PlannedQuery] = []
    for item in plan.queries:
        text = " ".join(item.query.split())
        if text.casefold() in seen:
            continue
        seen.add(text.casefold())
        freshness = config.run.window_days if config.flow is Flow.EVENT else None
        fresh.append(PlannedQuery(f"x{len(fresh) + 1:02d}", text, item.language.lower(), config.flow, freshness))
    return fresh[: config.expansion.max_queries]


def _names_found(candidates: PreparedCity) -> list[str]:
    """Venue and organiser names from the first pass, for follow-up queries."""
    names: list[str] = []
    for candidate in candidates.candidates:
        draft = candidate.draft
        if isinstance(draft, EventDraft):
            names += [name for name in (draft.venue.name, draft.organizer) if name]
        else:
            names.append(draft.name)
    return list(dict.fromkeys(names))[:MAX_NAMES_FOR_FOLLOW_UPS]
