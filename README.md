# TG discovery pipeline: standalone demo

This folder runs the Travel Gay discovery pipeline from the command line. Given a country and a list of cities, it
finds LGBTQ+ events or venues, merges and scores them, and writes a report for human review. Nothing is published.

The pipeline code under `tg_pipeline/domain`, `providers`, `llm` and `pipelines` is copied from the production service
with only the package name changed (`tg_discovery` to `tg_pipeline`). The parts that only the service needs are
removed: the HTTP API, the Postgres store, authentication and the run scheduler. The orchestration in
`tg_pipeline/demo` replaces the scheduler with a CLI and writes files instead of database rows. The folder has its
own dependencies, settings and tests, and imports nothing from outside it.

## Contents

```
tg-demo-pipeline/
  config.toml           run parameters (cities, flow, budget, radius, expansion, posters)
  examples/             Bangkok events with Thai-language expansion; New York venues, LGBTQ+ types only
  .env.example          credentials and the two governance switches (copy to .env)
  requirements.txt      runtime dependencies, pinned
  requirements-dev.txt  test and lint tools, pinned
  pyproject.toml        ruff, pyright (strict) and pytest settings
  posters/              images for the poster reader (not version-controlled)
  tg_pipeline/
    settings.py         reads .env
    domain/             data models, enums, URL / geo / fingerprint helpers; pure, no I/O
    providers/          one adapter per vendor behind two contracts; metered HTTP client; SSRF guard
    llm/                Bedrock client (OpenAI-compatible Responses API), output schemas, prompts
    pipelines/          query plans, extraction with quote verification, merge, scoring, geocoder
    demo/               the run, step by step (start with pipeline.py), report, CLI, extension points
  tests/                703 offline tests: unit tests and vendor contract tests on recorded fixtures
  typings/              type stubs for publicsuffixlist
```

## Quick start

Python 3.12. Run every command from this folder: the settings are read from `./.env`.

```
python -m venv .venv
.venv\Scripts\activate                  # macOS / Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env                  # macOS / Linux: cp .env.example .env, then fill in the keys

python -m tg_pipeline discover --dry-run              # providers, queries, worst-case cost; calls nothing
python -m tg_pipeline discover                        # real run, within [run] budget_usd
python -m tg_pipeline discover --flow venue --budget 0.5 --no-expand
python -m tg_pipeline --config examples/bangkok.toml discover
python -m tg_pipeline poster --dry-run                # images in posters/ and their worst-case cost
python -m tg_pipeline poster                          # read them with the vision model
```

A real run prints the queries as it asks them and ends with the report path, `runs/<time>-<flow>/report.html`.
Without any key, `--dry-run` still works and lists why each provider is skipped.

## The pipeline

```
 config.toml ─┐
              ▼
 1 Locate      city centre (config lat/lng, else OSM Nominatim) → square search area of 2 × radius_km
              ▼
 2 Query plan  events: 13 fixed queries, dated with this month and the next
               venues: 3 queries per venue type (10 types → 30 queries)
              ▼
 3 Collect     every query to every provider, in parallel (8 in flight, plus each vendor's own rate limit)
               ├─ search providers → pages ─→ AI reader (gpt-oss-120b) → drafts
               │    Exa (open web)            · answers must validate against a JSON schema
               │    SerpApi (Google events)   · every quote is checked against the page text
               │                              · a record citing a page it was not given is dropped
               └─ map providers → structured venues, no AI
                    SerpApi (Google Maps), OpenStreetMap Overpass (places tagged lgbtq=*)
              ▼
 4 Merge+score drafts of the same event or venue → one candidate, scored 0–1
               dropped with a reason: expired, cancelled, closed, outside_area, low_score, duplicate
              ▼
 5 Expand      if a city keeps fewer than min_candidates: the model writes up to 8 new queries
   (optional)  (local language, social platforms, follow-ups on names found) → steps 3–4 again
              ▼
 report.html · candidates.csv · candidates.json · run.json
```

Each stage is one function in `tg_pipeline/demo/pipeline.py`, in this order. The code behind each stage:

| Stage | Code |
|---|---|
| Query plan | `pipelines/common/queries.py` |
| Providers | `providers/search/exa.py`, `providers/search/serpapi_events.py`, `providers/maps/serpapi_maps.py`, `providers/opendata/osm_overpass.py`, `providers/opendata/nominatim.py` |
| AI reader | `pipelines/common/extractor.py`, `llm/bedrock_responses.py`, `llm/schemas.py`, `llm/prompts/*.md` |
| Merge | `pipelines/common/merge.py`, `domain/fingerprint.py` |
| Scoring | `pipelines/common/scoring.py` |
| Query expansion | `demo/expansion.py` |
| Poster reader | `demo/posters.py` |

## Controls

**Spending.** Every paid call goes through `providers/metering.py`. The call first reserves its worst-case cost from
the run's budget (`pipelines/common/budget.py`) and is refused with `BudgetExceededError` if the reservation does not
fit. After the vendor answers, the reservation is settled at the real cost: Exa's `costDollars`, the model's token
usage times the token price, SerpApi's price per search. A refused reservation stops further calls for that city;
what was already found is kept and reported. `budget_usd` is capped at 10 in the config and the budget class refuses
anything above 50. The cap is checked before each call. A call already in flight is not interrupted, so a single
call can settle slightly above its reservation.

**AI output.** The model gets no tool that writes data. It fills records that must validate against Pydantic schemas;
an invalid record is dropped and counted. Every LGBTQ+ evidence quote must appear on the page it cites: an exact
match after whitespace and case folding, or a fuzzy partial match of at least 90/100 (`quote_in_page`). A quote that
fails is removed and counted (`quotes_not_on_page`); the record is kept with weaker evidence. A record that cites no
page from its input is dropped (`items_citing_no_page`).

**Data kept.** Quotes are limited to 300 characters. Raw provider payloads are never written. Drafts derived from
Google (both SerpApi adapters) are scrubbed as soon as the provider answers. They keep only name, address,
coordinates, URLs and ids; phone, hours, description and price are kept only if the project owner sets
`KEEP_GOOGLE_DETAILS`. An organiser's email is kept only when it is a shared mailbox written on a cited page
(`domain/contacts.py`).

**Vendor terms.** A provider flagged `requires_acceptance` in `providers/registry.py` (both SerpApi adapters) is not
built until the project owner names it in `ACCEPTED_TERMS`. The terms read for each vendor are summarised at the top
of that module.

**Network and secrets.** Every page fetch (event pictures) goes through `providers/fetch/ssrf_guard.py`. Private,
loopback and link-local addresses are refused, and the connection is pinned to the checked IP. `robots.txt` is
honoured. Keys are read only from `.env`. Log lines mask anything that looks like a credential, including keys in
URLs (`tg_pipeline/logging.py`), and HTTP client logs are kept at WARNING.

**Failures.** A failed call is retried once on a transport error, 429 or 5xx, then counted. The other calls continue,
and the run is marked `partial` in the report. A city that cannot be located is reported and skipped. Model calls
that time out are not retried, because they are slow and billed.

## Output

| File | Content |
|---|---|
| `report.html` | Summary, cost by provider, each query and how many candidates it led to, candidates (paged, every field under "Details"), rejected drafts with their reason |
| `candidates.csv` | One row per candidate, every field. UTF-8 with BOM so spreadsheet tools read accents correctly |
| `candidates.json` | One record per candidate: merged draft, score and its parts, concerns, providers, queries behind it, fingerprint |
| `run.json` | Status, cost, calls, AI reader counters, errors, per-step timings |

Summary fields:

- **Candidates**: merged records kept after scoring; rejected drafts are not included.
- **Rejected**: drops by reason, with every dropped draft listed in the "Rejected" table.
- **AI reader**:
  - `pages_read`, `items_returned`: what the model read and what it returned.
  - `items_invalid`, `items_citing_no_page`: records dropped.
  - `quotes_not_on_page`: quotes removed by the verification.
- **Queries asked → "Candidates it led to"**: a candidate found by several queries is counted on each of their rows,
  so the column does not add up to the total.

## Measured cost

Real runs, prices as configured:

| Run | Calls | Cost | Breakdown | Result |
|---|---|---|---|---|
| Events, Bangkok, 2026-10-27 | 26 (13 queries × Exa + SerpApi) | 0.286 USD | Exa, SerpApi, model reading 137 pages | 83 candidates, 49 expired events rejected |
| Venues, New York, all 10 types, 2026-10-28 | 62 | 0.594 USD | Maps 0.30, Exa 0.21, model 0.08, OSM 0 | 508 candidates |

The cost follows the number of queries, not the size of the city, so it is predictable per run. The model is about
15% of it. SerpApi is billed as a monthly plan; the report prices each search at the Production plan rate
(0.010 USD), so its line is an allocation of the plan, not an extra charge.

Prices are recorded next to each adapter with the date they were read (`PriceSpec.verified_on`):

- Exa and SerpApi: read on 2026-10-08.
- Gemma 3: read on 2026-10-26.
- gpt-oss-120b: list price, not verified on the vendor's page.

Override the model prices in `.env` if they change.

## Extension points

Designed, not built here. The contracts are in `tg_pipeline/demo/extensions.py`. Each one has a `config.toml` table
(switching it on makes the run report it as skipped) and, where relevant, a CLI command that says it is planned.

| Extension | Plugs in | Contract |
|---|---|---|
| New data source, e.g. a social-platform API | Collect (step 3) | `SearchProvider` or `VenueProvider` + an `Entry` in `providers/registry.py`; no other change |
| Different or cheaper model | AI reader, expansion | Any OpenAI-compatible Responses endpoint: `EXTRACTOR_MODEL_ID`, `AWS_BEDROCK_OPENAI_URL` and prices in `.env` |
| Newsletters by email | Collect (step 3) | `NewsletterSource`: messages become pages for the same extractor |
| Known Travel Gay listings | After step 4 | `KnownSet`: matches with the merge's identity keys; drops or turns a match into an update proposal |
| Change monitor | Own schedule | `ChangeMonitor`: re-fetch, hash, extract only what changed |
| Verification | After step 4 | `Verifier`: confirm on the candidate's own page |
| Automatic approval | After step 4 | `ApprovalPolicy`: requires verified evidence, own page, two sources, no known match, plus sampled checks |

## Tests

```
pip install -r requirements-dev.txt
python -m pytest            # 703 tests, offline: HTTP is mocked (respx) or providers are fakes
python -m ruff check .
python -m pyright           # strict mode
```

- **Contract tests** (`tests/contract`) run each adapter against recorded vendor answers (`tests/fixtures`). They
  cover parsing, pricing, budget refusal, error handling and the Google scrub.
- **Unit tests** cover the extractor's checks, merge, scoring, URL and fingerprint rules, the SSRF guard, log
  masking, the full demo run with fake providers, and the shipped config files.

No test calls a vendor or reads your `.env`.

## Known limitations

- **No match against Travel Gay's listings yet** (`KnownSet`), so candidates include places Travel Gay already lists.
- **Missed merges without coordinates.** Exa results often have no coordinates. When the same place also comes from
  Google Maps under a slightly different name, the two may not merge. The New York venue run had about five such
  pairs.
- **The venue score is for ranking, not approval.** It does not weigh the LGBTQ+ level: by design the level is a label
  on venues, not a filter. The "easy approve" mark is therefore not suitable for automatic approval without the
  `Verifier` and `KnownSet` steps.
- **OpenStreetMap's public Overpass instance** is for fair use and can time out on large areas. Its policy asks
  commercial users to self-host.
- **Model JSON failures.** A model answer that is not valid JSON fails its batch of pages. The failure is counted and
  not retried.
