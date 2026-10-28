"""The run's output: one folder per run with report.html, candidates.csv, candidates.json and run.json.

    report.html       summary, cost by provider, the queries asked and what each led to, candidates, rejected drafts
    candidates.csv    one row per candidate, every field (UTF-8 with BOM so spreadsheet tools read it correctly)
    candidates.json   one record per candidate: the merged draft, score parts, concerns, providers, queries behind it
    run.json          the run summary: status, cost, calls, AI reader counters, errors, timings

Nothing here is published: candidates wait for review. Third-party text is limited to quotes of at most
``QUOTE_CHARS`` characters; raw provider payloads are never written.
"""

import csv
import html
import json
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path

from tg_pipeline.demo.config import DemoConfig
from tg_pipeline.demo.kit import Kit
from tg_pipeline.demo.results import CityResult
from tg_pipeline.domain.models import EventDraft, EventOccurrence, VenueDraft
from tg_pipeline.pipelines.discovery import Dropped, Prepared

QUOTE_CHARS = 300  # data rule: never keep more than 300 characters of a third-party page


@dataclass(frozen=True, slots=True)
class Row:
    """One candidate: the main columns of the HTML table, and every other field in ``details``."""

    city: str
    name: str
    when: str
    place: str
    lgbtq: str
    score: float
    providers: str
    quote: str
    source: str
    expansion: str  # "new": only the expansion found it; "also": the first pass found it too; "": not expansion
    expansion_queries: list[str]  # the expansion queries that led to it
    asked_by: list[str]  # every query that led to it, first pass and expansion
    details: dict[str, str]  # every other field that has a value, for the CSV and the "Details" column
    record: dict[str, object]  # the whole candidate, for candidates.json


@dataclass(slots=True)
class Summary:
    """What the run did and cost, as written to ``run.json``."""

    flow: str
    country: str
    started_at: str
    status: str  # "succeeded", or "partial" when a call failed, a city had a problem or the budget stopped the run
    budget_usd: float
    cost_usd: float  # settled cost of every call, as read from the vendors' answers (token usage for the model)
    cost_by_provider: dict[str, float]
    providers: list[str]
    skipped: dict[str, str]
    calls_ok: int
    calls_failed: int
    stopped_by_budget: bool
    candidates: int
    from_expansion: int
    rejected: dict[str, int]
    drafts_by_provider: dict[str, int]
    ai_reader: dict[str, int]
    questions: dict[str, list[dict[str, str]]]  # city -> [{"id", "round", "language", "query"}], in the order asked
    errors: list[str]
    problems: dict[str, str]
    timing: dict[str, dict[str, object]]


def summarize(config: DemoConfig, kit: Kit, cities: Sequence[CityResult], started: datetime) -> Summary:
    rejected: Counter[str] = Counter()
    drafts: Counter[str] = Counter()
    reading: Counter[str] = Counter()
    errors: Counter[str] = Counter()
    calls = failed = 0
    stopped = False
    timing: dict[str, dict[str, object]] = {}
    for city in cities:
        rejected.update(city.candidates.rejected)
        if city.found is not None:
            stats = city.found.batch.stats
            drafts.update(stats.drafts_by_provider)
            reading.update(city.found.reading)
            errors.update(stats.errors)
            calls, failed = calls + stats.calls, failed + stats.failed_calls
            stopped = stopped or stats.stopped_by_budget
            timing[city.name] = {"seconds": city.seconds, **stats.busy()}
    problems = {city.name: city.problem for city in cities if city.problem}
    spent = sorted(kit.budget.spent_by_provider().items(), key=lambda item: -item[1])
    return Summary(
        flow=config.flow.value,
        country=config.run.country,
        started_at=started.isoformat(timespec="seconds"),
        status="partial" if problems or failed or stopped else "succeeded",
        budget_usd=config.run.budget_usd,
        cost_usd=round(kit.budget.spent_usd, 4),
        cost_by_provider={name: round(usd, 4) for name, usd in spent},
        providers=[provider.name for provider in (*kit.providers.search, *kit.providers.venue)],
        skipped=kit.providers.skipped,
        calls_ok=calls,
        calls_failed=failed,
        stopped_by_budget=stopped,
        candidates=sum(len(city.candidates.candidates) for city in cities),
        from_expansion=sum(len(city.from_expansion) for city in cities),
        rejected=dict(rejected),
        drafts_by_provider=dict(drafts),
        ai_reader=dict(reading),
        questions={
            city.name: [
                {
                    "id": q.id,
                    "round": "expansion" if q in city.expansion else "first",
                    "language": q.language,
                    "query": q.text,
                }
                for q in (*city.questions, *city.expansion)
            ]
            for city in cities
            if city.questions
        },
        errors=[message for message, _ in errors.most_common(5)],
        problems=problems,
        timing=timing,
    )


def rows_of(cities: Sequence[CityResult], today: date) -> list[Row]:
    rows = [_row(city, candidate, today) for city in cities for candidate in city.candidates.candidates]
    return sorted(rows, key=lambda row: (row.city, -row.score))


def _row(city: CityResult, candidate: Prepared, today: date) -> Row:
    draft = candidate.draft
    evidence = draft.lgbtq.evidence if draft.lgbtq else []
    when, place, details = _describe(draft, today)
    questions: set[tuple[str, str]] = city.found.questions_behind(draft) if city.found else set()
    expansion_queries = sorted(text for question_id, text in questions if question_id.startswith("x"))
    expansion = "new" if candidate.fingerprint in city.from_expansion else "also" if expansion_queries else ""
    details |= {
        "found by queries": " | ".join(
            sorted(f"{text} [expansion]" if question_id.startswith("x") else text for question_id, text in questions)
        ),
        "evidence": " | ".join(f"{item.quote[:QUOTE_CHARS]} ({item.url})" for item in evidence),
        "sources": " | ".join(f"{source.url} ({source.provider})" for source in draft.sources),
        "score parts": ", ".join(f"{name} {value:.2f}" for name, value in candidate.scored.parts.items()),
        "concerns": "; ".join(candidate.scored.concerns),
    }
    return Row(
        city=city.name,
        name=draft.name,
        when=when,
        place=place,
        lgbtq=draft.lgbtq.level.value if draft.lgbtq else "",
        score=round(candidate.scored.total, 2),
        providers=", ".join(candidate.providers),
        quote=evidence[0].quote[:QUOTE_CHARS] if evidence else "",
        source=draft.sources[0].url if draft.sources else "",
        expansion=expansion,
        expansion_queries=expansion_queries,
        asked_by=sorted(text for _, text in questions),
        details={name: value for name, value in details.items() if value},
        record={
            "city": city.name,
            "score": candidate.scored.total,
            "score_parts": candidate.scored.parts,
            "concerns": candidate.scored.concerns,
            "providers": candidate.providers,
            "expansion": expansion,
            "expansion_queries": expansion_queries,
            "found_by_queries": sorted(text for _, text in questions),
            "fingerprint": candidate.fingerprint,
            candidate.flow.value: draft.model_dump(mode="json", exclude_defaults=True),
        },
    )


def dropped_of(cities: Sequence[CityResult], today: date) -> list[tuple[object, ...]]:
    """The drafts each city dropped, one table row each, grouped by reason: what the "Rejected" count stands for."""
    rows = [_dropped_row(city.name, dropped, today) for city in cities for dropped in city.candidates.dropped]
    return sorted(rows, key=lambda row: (str(row[0]), str(row[1]), str(row[2])))


def _dropped_row(city: str, dropped: Dropped, today: date) -> tuple[object, ...]:
    draft = dropped.draft
    when, place, details = _describe(draft, today)
    details["sources"] = " | ".join(f"{source.url} ({source.provider})" for source in draft.sources)
    return (
        city,
        dropped.reason,
        draft.name,
        when,
        place,
        ", ".join(dropped.providers),
        "; ".join(dropped.scored.concerns),
        draft.sources[0].url if draft.sources else "",
        _details_cell({name: value for name, value in details.items() if value}),
    )


def _describe(draft: EventDraft | VenueDraft, today: date) -> tuple[str, str, dict[str, str]]:
    """The "When" and "Place" columns and the detail fields of a draft."""
    if isinstance(draft, EventDraft):
        place = ", ".join(part for part in (draft.venue.name, draft.venue.address) if part)
        return next_date(draft, today), place, _event_details(draft)
    return "", ", ".join(part for part in (draft.venue_type, draft.address) if part), _venue_details(draft)


def next_date(draft: EventDraft, today: date) -> str:
    """The next date the event happens (or its last one, if every date is over), and how many others it has."""
    if not draft.occurrences:
        return ""
    upcoming = [occurrence for occurrence in draft.occurrences if occurrence.last_date >= today]
    shown = min(upcoming or draft.occurrences, key=lambda occurrence: occurrence.start_date)
    others = len(draft.occurrences) - 1
    return _occurrence(shown) + (f" (+{others} more)" if others else "")


def _occurrence(occurrence: EventOccurrence) -> str:
    text = occurrence.start_date.isoformat()
    if occurrence.start_time:
        text += f" {occurrence.start_time:%H:%M}"
    if occurrence.end_date and occurrence.end_date != occurrence.start_date:
        text += f" → {occurrence.end_date.isoformat()}"
    if occurrence.end_time:
        text += f" → {occurrence.end_time:%H:%M}"
    return text + (" (year guessed)" if occurrence.date_inferred else "")


def _event_details(draft: EventDraft) -> dict[str, str]:
    venue, links = draft.venue, draft.links
    return {
        "all dates": " | ".join(_occurrence(occurrence) for occurrence in draft.occurrences),
        "status": draft.status.value,
        "event type": draft.event_type.value,
        "recurring": draft.recurring_type.value,
        "audience": draft.audience.value,
        "venue": venue.name or "",
        "address": venue.address or "",
        "map point": f"{venue.lat}, {venue.lng}" if venue.lat is not None and venue.lng is not None else "",
        "organiser": draft.organizer or "",
        "organiser link": draft.organizer_url or "",
        "organiser email": draft.organizer_email or "",  # shared mailboxes only (domain/contacts.py)
        "organiser phone": draft.organizer_phone or "",
        "price": draft.price_text or "",
        "official page": links.official or "",
        "tickets": links.tickets or "",
        "facebook": links.facebook or "",
        "instagram": links.instagram or "",
        "description": draft.description or "",
        "pictures": " | ".join(image.url for image in draft.images),
    }


def _venue_details(draft: VenueDraft) -> dict[str, str]:
    return {
        "type": draft.venue_type or "",
        "address": draft.address or "",
        "map point": f"{draft.lat}, {draft.lng}" if draft.lat is not None and draft.lng is not None else "",
        "website": draft.website or "",
        "phone": draft.phone or "",
        "opening hours": draft.opening_hours or "",
        "price": draft.price_text or "",
        "operating status": draft.operating_status.value,
        "socials": " | ".join(f"{network}: {url}" for network, url in draft.socials.items()),
        "ids": " | ".join(f"{name}: {value}" for name, value in draft.external_ids.items()),
        "description": draft.description or "",
    }


def write_report(
    config: DemoConfig,
    summary: Summary,
    rows: Sequence[Row],
    started: datetime,
    dropped: Sequence[Sequence[object]] = (),
) -> Path:
    folder = Path(config.run.output_dir) / f"{started:%Y%m%d-%H%M%S}-{config.flow.value}"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "run.json").write_text(json.dumps(asdict(summary), indent=2, ensure_ascii=False), encoding="utf-8")
    records = [row.record for row in rows]
    (folder / "candidates.json").write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    main = ["city", "name", "when", "place", "lgbtq", "score", "providers", "quote", "source", "expansion"]
    extra = list(dict.fromkeys(name for row in rows for name in row.details))  # every detail any row has
    with (folder / "candidates.csv").open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.writer(handle)
        writer.writerow([*main, "expansion queries", *extra])
        writer.writerows(
            [getattr(row, name) for name in main]
            + [" | ".join(row.expansion_queries)]
            + [row.details.get(name, "") for name in extra]
            for row in rows
        )
    (folder / "report.html").write_text(render_html(summary, rows, dropped), encoding="utf-8")
    return folder


def render_html(summary: Summary, rows: Sequence[Row], dropped: Sequence[Sequence[object]] = ()) -> str:
    facts = [
        ("Status", summary.status),
        ("Cost (USD)", f"{summary.cost_usd} of {summary.budget_usd}"),
        ("Candidates", summary.candidates),
        ("Found only by query expansion", summary.from_expansion),
        ("Rejected", json.dumps(summary.rejected)),
        ("Providers", ", ".join(summary.providers)),
        ("Skipped", json.dumps(summary.skipped)),
    ]
    costs = [(name, f"{usd:.4f}") for name, usd in summary.cost_by_provider.items()]
    head = ["City", "Name", "When", "Place", "LGBTQ+", "Score", "Expansion", "Providers", "Quote", "Source", "Details"]
    body = [
        (
            r.city,
            r.name,
            r.when,
            r.place,
            r.lgbtq,
            r.score,
            _expansion_note(r),
            r.providers,
            r.quote,
            r.source,
            _details_cell(r.details),
        )
        for r in rows
    ]
    asked = "".join(
        f"<h3>{html.escape(city)}</h3>"
        + html_table(
            ["Id", "Round", "Language", "Query", "Candidates it led to", "Only the expansion found"],
            _yield(city, questions, rows),
        )
        for city, questions in summary.questions.items()
    )
    dropped_head = ["City", "Reason", "Name", "When", "Place", "Providers", "Concerns", "Source", "Details"]
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Discovery run</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 24px; color: #14213d; }}
table {{ border-collapse: collapse; margin: 12px 0 24px; font-size: 14px; }}
th, td {{ border: 1px solid #dcdde0; padding: 6px 8px; text-align: left; vertical-align: top; }}
th {{ background: #e9eef5; }}
td {{ max-width: 420px; overflow-wrap: anywhere; }}
dt {{ font-weight: 600; margin-top: 6px; }}
dd {{ margin: 0 0 0 12px; }}
summary {{ cursor: pointer; color: #2f6fb0; }}
.pager {{ display: flex; gap: 6px; align-items: center; flex-wrap: wrap; margin-top: 8px; font-size: 14px; }}
.pager span {{ margin: 0 6px; }}
.pager label {{ margin-left: 12px; }}
</style></head><body>
<h1>Discovery run · {html.escape(summary.flow)} · {html.escape(summary.country)}</h1>
<p>Started {html.escape(summary.started_at)}. Nothing here is published: candidates wait for review.</p>
<h2>Summary</h2>{html_table(["", ""], facts)}
<h2>Cost by provider</h2>{html_table(["Provider", "USD"], costs)}
<h2>Seed queries</h2>
<p>"first": the standard seed queries. "expansion": written by the model on the second pass. A candidate found by
several queries is counted on each of their rows.</p>
<p>This seed set is a starting point, not a fixed list. It can be extended and rebuilt from data mining: the queries,
wordings, languages and platforms that led to the most candidates here (and to approved listings later) can be promoted
into the seed set for each city, and those that led to nothing retired.</p>{asked}
<h2>Candidates</h2>{html_table(head, body, paged=True)}
<h2>Rejected ({len(dropped)})</h2>
<p>Merged drafts the scoring dropped, with the reason; they are not in the candidates or the CSV.</p>
{html_table(dropped_head, dropped, paged=True)}
<script>{PAGER_SCRIPT}</script>
</body></html>
"""


def _expansion_note(row: Row) -> "Html":
    """The Expansion column: whether the second pass found this candidate, and with which queries."""
    if not row.expansion:
        return Html("")
    label = "NEW · only the expansion found it" if row.expansion == "new" else "also found by the expansion"
    asked = "".join(f"<li>{html.escape(text)}</li>" for text in row.expansion_queries)
    return Html(f"<b>{label}</b><ul>{asked}</ul>")


def _yield(city: str, asked: Sequence[dict[str, str]], rows: Sequence[Row]) -> list[tuple[object, ...]]:
    """For each query of a city: how many candidates it led to and, for expansion ones, how many only it found."""
    mine = [row for row in rows if row.city == city]
    table: list[tuple[object, ...]] = []
    for question in asked:
        text, expansion = question["query"], question["round"] == "expansion"
        led_to = sum(text in row.asked_by for row in mine)
        only = sum(text in row.expansion_queries and row.expansion == "new" for row in mine) if expansion else ""
        table.append((question["id"], question["round"], question["language"], text, led_to, only))
    return table


def html_table(head: Sequence[str], body: Sequence[Sequence[object]], *, paged: bool = False) -> str:
    """An HTML table; ``paged`` ones get page controls from ``PAGER_SCRIPT`` when the page opens."""
    header = "".join(f"<th>{html.escape(name)}</th>" for name in head)
    lines = "".join("<tr>" + "".join(f"<td>{_cell(value)}</td>" for value in row) + "</tr>" for row in body)
    attributes = ' class="paged"' if paged else ""
    return f"<table{attributes}><thead><tr>{header}</tr></thead><tbody>{lines}</tbody></table>"


# Shows one page of rows of every ``table.paged`` at a time; without JavaScript every row stays visible.
PAGER_SCRIPT = """
for (const table of document.querySelectorAll("table.paged")) {
  const rows = [...table.tBodies[0].rows];
  if (rows.length <= 25) continue;
  const bar = document.createElement("div");
  bar.className = "pager";
  bar.innerHTML = '<button data-go="first">« First</button><button data-go="prev">Prev</button>'
    + '<span></span><button data-go="next">Next</button><button data-go="last">Last »</button>'
    + '<label>Rows per page <select><option>25</option><option>50</option><option>100</option>'
    + '<option value="0">all</option></select></label>';
  table.before(bar);
  const label = bar.querySelector("span"), size = bar.querySelector("select");
  let page = 0;
  const show = () => {
    const per = Number(size.value) || rows.length, pages = Math.ceil(rows.length / per);
    page = Math.min(Math.max(page, 0), pages - 1);
    rows.forEach((row, i) => { row.hidden = Math.floor(i / per) !== page; });
    const from = page * per + 1, to = Math.min((page + 1) * per, rows.length);
    label.textContent = `Rows ${from} to ${to} of ${rows.length} · page ${page + 1} of ${pages}`;
    for (const button of bar.querySelectorAll("button")) {
      const back = button.dataset.go === "first" || button.dataset.go === "prev";
      button.disabled = back ? page === 0 : page === pages - 1;
    }
  };
  bar.addEventListener("click", (event) => {
    const go = event.target.dataset && event.target.dataset.go;
    if (!go) return;
    page = { first: 0, prev: page - 1, next: page + 1, last: Infinity }[go];
    show();
    table.scrollIntoView({ block: "nearest" });
  });
  size.addEventListener("change", () => { page = 0; show(); });
  show();
}
"""


class Html(str):
    """Markup this module built itself, so ``_cell`` leaves it as it is."""


def _cell(value: object) -> str:
    """Escape the text and turn bare URLs into links; ``Html`` passes through."""
    if isinstance(value, Html):
        return value
    return re.sub(r"(https?://[^\s<|]+)", r'<a href="\1">\1</a>', html.escape(str(value)))


def _details_cell(details: dict[str, str]) -> Html:
    """Every other field, folded away until the reader clicks."""
    lines = "".join(f"<dt>{html.escape(name)}</dt><dd>{_cell(value)}</dd>" for name, value in details.items())
    return Html(f"<details><summary>{len(details)} fields</summary><dl>{lines}</dl></details>")
