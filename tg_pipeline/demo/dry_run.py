"""Dry run: print the providers, the queries and the worst-case cost of the run, without calling anything.

The worst case per query is: each search provider's highest price for ``PAGES_PER_SEARCH`` results, one full AI
reading of those pages (every page at its maximum length, the model using all of its output tokens), and each map
provider's price. Real runs cost far less, because pages are shorter and the model rarely uses its full output.
The budget is enforced on real runs regardless of this estimate (see ``RunConfig.budget_usd``).
"""

from datetime import date

from tg_pipeline.demo.config import DemoConfig
from tg_pipeline.demo.kit import Kit
from tg_pipeline.demo.pipeline import PAGES_PER_SEARCH, build_queries
from tg_pipeline.llm.bedrock_responses import ESTIMATED_CHARS_PER_TOKEN, TokenPrice
from tg_pipeline.providers.search.exa import MAX_CONTENT_CHARS, worst_case_usd
from tg_pipeline.settings import DemoSettings


def worst_case_per_query(config: DemoConfig, kit: Kit, settings: DemoSettings) -> float:
    """The most one query can cost across every provider that would answer it."""
    reading_usd = 0.0
    if kit.reader is not None:
        price = TokenPrice(settings.extractor_input_usd_per_1m_tokens, settings.extractor_output_usd_per_1m_tokens)
        page_tokens = PAGES_PER_SEARCH * MAX_CONTENT_CHARS // ESTIMATED_CHARS_PER_TOKEN
        reading_usd = price.cost(page_tokens, settings.extractor_max_output_tokens)
    per_question = 0.0
    for provider in kit.search_providers(config.flow):
        # Exa bills the pages of text it returns on top of its price per search.
        search_usd = worst_case_usd("auto", PAGES_PER_SEARCH) if provider.name == "exa" else provider.price.cost()
        per_question += search_usd + reading_usd
    per_question += sum(provider.price.cost() for provider in kit.map_providers(config.flow) if not provider.queryless)
    return per_question


def dry_run(config: DemoConfig, kit: Kit, settings: DemoSettings, today: date) -> float:
    """Print the plan and return the worst-case cost of the whole run."""
    per_question = worst_case_per_query(config, kit, settings)
    print(f"Providers: {[provider.name for provider in (*kit.providers.search, *kit.providers.venue)]}")
    print(f"Skipped:   {kit.providers.skipped}")
    if not kit.search_providers(config.flow) and not kit.map_providers(config.flow):
        print(f"No provider can answer {config.flow.value} queries yet: a real run would stop here. See .env.example.")
    total = 0.0
    for request in config.cities:
        questions = build_queries(config, request.name, today)
        extra = config.expansion.max_queries if config.expansion.enabled else 0
        city_max = (len(questions) + extra) * per_question
        total += city_max
        print(f"\n{request.name}: {len(questions)} queries (+ up to {extra} on expansion), at most {city_max:.3f} USD")
        for question in questions:
            print(f"  {question.id}  {question.text}")
    print(f"\nWorst case for the whole run: {total:.3f} USD; the budget stops it at {config.run.budget_usd:.2f} USD.")
    print("Real runs cost far less than the worst case: see the cost by provider in a report.")
    return total
