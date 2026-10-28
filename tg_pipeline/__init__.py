"""TG discovery pipeline, standalone demo build.

Finds LGBTQ+ events and venues in a set of cities, merges and scores them, and writes a report for human review.
Nothing is published: the output is a set of files (HTML, CSV, JSON).

Package layout (each layer only imports from the layers above it):

    domain/      pure data models and helpers: enums, drafts, URL/geo/fingerprint logic. No I/O.
    providers/   one adapter per vendor behind two contracts (``SearchProvider``, ``VenueProvider``), plus the
                 metered HTTP client every paid call goes through (budget, retries, rate limits) and the SSRF guard.
    llm/         the Bedrock client (OpenAI-compatible Responses API) and the JSON schemas the model must answer with.
    pipelines/   the deterministic core: query plans, extraction with quote verification, merge, scoring.
    demo/        the orchestration of one run from the command line, the report, query expansion, the poster
                 reader and the extension points.

The modules under domain/, providers/, llm/ and pipelines/ are copied from the production service with only the
package name changed; the service-only parts (HTTP API, Postgres store, run scheduler) are not included.
"""

__version__ = "0.1.0"
