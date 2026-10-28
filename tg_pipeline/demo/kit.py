"""Everything a run calls out to, built once from the settings and the config, all spending from one budget."""

from dataclasses import dataclass
from typing import overload

import httpx

from tg_pipeline.demo.config import DemoConfig
from tg_pipeline.domain.enums import Flow
from tg_pipeline.domain.models import EventDraft, VenueDraft, scrub_google_derived
from tg_pipeline.llm.bedrock_responses import BedrockResponsesClient
from tg_pipeline.llm.factory import bedrock_from_settings
from tg_pipeline.pipelines.common.budget import Budget
from tg_pipeline.pipelines.common.extractor import Extractor
from tg_pipeline.pipelines.common.pictures import PictureFinder
from tg_pipeline.pipelines.geocoder import LiveGeocoder
from tg_pipeline.providers.base import SearchProvider, VenueProvider
from tg_pipeline.providers.fetch.page_fetch import HttpxPageFetcher
from tg_pipeline.providers.metering import MeteredHttp
from tg_pipeline.providers.opendata.nominatim import Nominatim
from tg_pipeline.providers.registry import Built, build_providers
from tg_pipeline.settings import DemoSettings


@dataclass(slots=True)
class Kit:
    """The run's outside world.

    Every paid call (search, maps, model) goes through a ``MeteredHttp`` bound to ``budget``: the call reserves its
    worst-case cost first, is refused with ``BudgetExceededError`` if that does not fit, and settles at the real cost
    read from the vendor's answer.
    """

    providers: Built  # .search (Exa, SerpApi events), .venue (OpenStreetMap, SerpApi Maps), .skipped (and why)
    model: BedrockResponsesClient | None  # gpt-oss: reads pages (through ``reader``) and writes expansion queries
    reader: Extractor | None
    geocoder: LiveGeocoder
    pictures: PictureFinder | None
    budget: Budget
    keep_google_details: bool

    def search_providers(self, flow: Flow) -> list[SearchProvider]:
        return [provider for provider in self.providers.search if flow in provider.flows]

    def map_providers(self, flow: Flow) -> list[VenueProvider]:
        return self.providers.venue if flow is Flow.VENUE else []

    @overload
    def keep(self, provider: SearchProvider | VenueProvider, draft: VenueDraft) -> VenueDraft: ...
    @overload
    def keep(self, provider: SearchProvider | VenueProvider, draft: EventDraft) -> EventDraft: ...
    def keep(self, provider: SearchProvider | VenueProvider, draft: VenueDraft | EventDraft) -> VenueDraft | EventDraft:
        """Data rule: a draft derived from Google keeps only names, addresses, coordinates, links and ids.

        Applied as soon as a provider answers, before the draft is merged, scored or written anywhere.
        """
        if not provider.google_derived:
            return draft
        return scrub_google_derived(draft, keep_details=self.keep_google_details)


def build_kit(config: DemoConfig, settings: DemoSettings, client: httpx.AsyncClient) -> Kit:
    budget = Budget(config.run.budget_usd)
    # The registry (providers/registry.py) lists every adapter and what it needs. A provider is built only when its
    # credential is in .env and, if it is flagged ``requires_acceptance``, when the owner named it in ACCEPTED_TERMS;
    # every other one lands in ``.skipped`` with the reason, and the run carries on without it.
    providers = build_providers(
        settings, client, budget, names=config.run.providers or None, accepted=settings.accepted
    )
    for name in config.extensions_requested():
        providers.skipped[name] = "extension point, not implemented in this build (see demo/extensions.py)"
    model = bedrock_from_settings(settings, client, budget) if providers.search else None
    reader = (
        Extractor(
            model, max_output_tokens=settings.extractor_max_output_tokens, log_page_chars=settings.log_page_text_chars
        )
        if model
        else None
    )
    nominatim = None
    if settings.nominatim_user_agent:  # OpenStreetMap's geocoder, rate limited to one request a second by its policy
        http = MeteredHttp(
            Nominatim.name,
            Nominatim.price,
            client,
            budget,
            max_concurrency=Nominatim.max_concurrency,
            min_interval_s=Nominatim.min_interval_s,
        )
        nominatim = Nominatim(http, settings.nominatim_user_agent)
    return Kit(
        providers=providers,
        model=model,
        reader=reader,
        geocoder=LiveGeocoder(nominatim, config.run.radius_km),
        pictures=PictureFinder(HttpxPageFetcher(client)) if config.run.event_pictures else None,
        budget=budget,
        keep_google_details=settings.keep_google_details,
    )
