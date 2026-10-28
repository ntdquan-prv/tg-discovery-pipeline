# TG discovery pipeline: demo

This is a mini demo of the Travel Gay discovery pipeline. It runs the whole flow end to end from the command line on a
few cities, to show that the approach works. Given a country and a list of cities, it finds LGBTQ+ events or venues,
merges and scores them, and writes a report for human review. Nothing is published.

The demo is kept small on purpose. The same pipeline is built to extend and to scale up. New data sources, models and
review steps plug in behind fixed contracts. More cities, countries and queries only add parallel calls under the same
budget and rate limits.

## Run

Python 3.12. Run every command from this folder: the settings are read from `./.env`.

```
python -m venv .venv
.venv\Scripts\activate                  # macOS / Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env                  # macOS / Linux: cp .env.example .env, then fill in the keys
```

```
python -m tg_pipeline discover --dry-run              # providers, queries, worst-case cost; calls nothing
python -m tg_pipeline discover                        # real run, within [run] budget_usd
python -m tg_pipeline discover --flow venue --budget 0.5 --no-expand
python -m tg_pipeline --config examples/bangkok.toml discover
python -m tg_pipeline poster --dry-run                # images in posters/ and their worst-case cost
python -m tg_pipeline poster                          # read them with the vision model
```

What to set:

- `.env`: API keys (Bedrock, Exa, SerpApi), `ACCEPTED_TERMS` for SerpApi and the OpenStreetMap user agent. Without
  any key, `--dry-run` still works and lists why each provider is skipped.
- `config.toml`: flow (`event` or `venue`), country, cities, budget, search radius and query expansion. Each key is
  explained in the file. `examples/` holds two more configs: Bangkok events and New York venues.

A real run prints the queries as it asks them and ends with the report path, `runs/<time>-<flow>/report.html`. The
same folder holds `candidates.csv`, `candidates.json` and `run.json` (status, cost, calls, errors, timings).

## The pipeline

```
 config.toml ─┐
              ▼
 1 Locate      city centre (config lat/lng, else OSM Nominatim) → square search area of 2 × radius_km
              ▼
 2 Seed        events: 13 fixed queries, dated with this month and the next
   queries     venues: 3 queries per venue type (10 types → 30 queries)
              ▼
 3 Collect     every query to every provider, in parallel
               ├─ search providers → pages ─→ AI reader → drafts (each quote checked against the page)
               │    Exa (open web), SerpApi (Google events)
               └─ map providers → structured venues, no AI
                    SerpApi (Google Maps), OpenStreetMap Overpass
              ▼
 4 Merge+score drafts of the same event or venue → one candidate, scored 0–1
              ▼
 5 Expand      if a city has too few candidates: the model writes new queries, then steps 3–4 again
   (optional)
              ▼
 report.html · candidates.csv · candidates.json · run.json
```

Each stage is one function in `tg_pipeline/demo/pipeline.py`, in this order.

## Structure

```
tg-demo-pipeline/
  config.toml           run parameters
  examples/             more configs: Bangkok events, New York venues
  .env.example          credentials and vendor-terms switches (copy to .env)
  requirements.txt      runtime dependencies, pinned
  requirements-dev.txt  test and lint tools, pinned
  posters/              images for the poster reader (not version-controlled)
  tg_pipeline/
    demo/               the run step by step (start with pipeline.py), CLI, report, extension points
    pipelines/          seed queries, AI extraction, merge, scoring, geocoder
    providers/          one adapter per data source, metered HTTP client, budget, SSRF guard
    llm/                Bedrock client, output schemas, prompts
    domain/             data models and helpers; pure, no I/O
    settings.py         reads .env
  tests/                offline unit and vendor contract tests
```

| Stage | Code |
|---|---|
| Seed queries | `pipelines/common/queries.py` |
| Providers | `providers/search/`, `providers/maps/`, `providers/opendata/` |
| AI reader | `pipelines/common/extractor.py`, `llm/` |
| Merge and scoring | `pipelines/common/merge.py`, `pipelines/common/scoring.py` |
| Query expansion | `demo/expansion.py` |
| Poster reader | `demo/posters.py` |
| Extension points | `demo/extensions.py` |

The code under `domain`, `providers`, `llm` and `pipelines` comes from the production service. `demo` replaces the
service's API, database and scheduler with a CLI that writes files.

## Tests

```
pip install -r requirements-dev.txt
python -m pytest            # offline: no test calls a vendor or reads your .env
python -m ruff check .
python -m pyright
```
