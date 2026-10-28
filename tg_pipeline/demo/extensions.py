"""Extension points: what is designed but not built in this demo, and the contract each one plugs into.

Nothing in this module runs. Each extension is written as a ``Protocol`` (the interface an implementation must
satisfy) with the place in the pipeline where it plugs in, so that adding it does not change the stages around it.
Two kinds of extension need no new interface at all, because the pipeline is already built around contracts:

    New data source     implement ``providers.base.SearchProvider`` (pages that need reading) or
                        ``providers.base.VenueProvider`` (structured venues), add an ``Entry`` to
                        ``providers/registry.py``. The source then gets every query, its calls are metered against the
                        budget, its pages go through the same extractor and quote checks, and its drafts through the
                        same merge and scoring. Example: a social-platform API (SocialCrawl) as a ``SearchProvider``.
    Different model     the extractor talks to any OpenAI-compatible Responses endpoint: change
                        ``EXTRACTOR_MODEL_ID`` / ``AWS_BEDROCK_OPENAI_URL`` and the token prices in ``.env``. The
                        answer must still validate against the schemas in ``llm/schemas.py``; nothing else changes.

The config file already accepts a table per extension (``[socialcrawl]``, ``[newsletters]``, ``[monitor]``,
``[known_set]``); switching one on makes the run report it as skipped, so a config written for a later build fails
loudly instead of silently doing less.
"""

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from tg_pipeline.domain.models import EventDraft, VenueDraft
from tg_pipeline.pipelines.discovery import Prepared
from tg_pipeline.providers.base import SearchHit

# ── Inputs beyond web search ──────────────────────────────────────────────────────────────────────────────────────


class NewsletterSource(Protocol):
    """Newsletters sent to a dedicated inbox (e.g. AWS SES receiving into S3), as pages for the extractor.

    Plugs in before stage 3: each message becomes one or more ``SearchHit`` (subject as title, the visible text as
    content, the "view in browser" link or a stable message URL as ``url``). Tracking redirects in links are resolved
    to their final URL through the SSRF-guarded fetcher before they are kept. From there the extractor, quote checks,
    merge and scoring are unchanged; the provider name ``newsletter`` marks the source in the report.
    """

    async def messages(self, since: datetime) -> AsyncIterator[SearchHit]:
        """Every newsletter received since ``since``, one hit per message."""
        ...


# ── Known Travel Gay listings ─────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class KnownListing:
    """A venue or event already on Travel Gay, as exported from its database (read-only)."""

    listing_id: int
    kind: Literal["venue", "event"]
    name: str
    city: str
    country: str
    website: str | None = None
    lat: float | None = None
    lng: float | None = None


class KnownSet(Protocol):
    """Matches a candidate against what Travel Gay already lists, so reviewers only see what is new.

    Plugs in after stage 4: a candidate that matches a listing is either dropped (nothing new) or turned into an
    "update" proposal when a field differs. Matching reuses the identity keys of the merge step
    (``domain.fingerprint.venue_keys``: website domain, external ids, normalised name + geohash), so a candidate and a
    listing match under exactly the same rules as two drafts do.
    """

    def match(self, draft: VenueDraft | EventDraft, scope: str) -> KnownListing | None:
        """The listing this draft describes, or ``None`` if it is new."""
        ...


class ChangeMonitor(Protocol):
    """Re-checks known listings for changes: closures, new hours, a new event on the venue's own page.

    Runs on its own schedule, not inside a discovery run. Per listing: fetch its website through the SSRF-guarded
    fetcher, compare a normalised text hash with the last one (or use a hosted service such as changedetection.io),
    and only when the page changed, send it to the same extractor. The output is a list of proposed changes with the
    quote that supports each, reviewed like candidates. Unchanged pages cost a fetch and no model call.
    """

    async def check(self, listings: Sequence[KnownListing]) -> list[Prepared]:
        """Proposed updates for the listings whose pages changed."""
        ...


# ── Verification and approval ─────────────────────────────────────────────────────────────────────────────────────


class Verifier(Protocol):
    """Confirms a candidate on its own official page before it can be approved without a reviewer.

    Plugs in after stage 4, for candidates that pass the score threshold: fetch the official page (or ticket page)
    through the SSRF-guarded fetcher, extract again, and confirm name, date and venue against the merged record.
    """

    async def verify(self, candidate: Prepared) -> bool:
        """Whether the candidate's own page confirms it."""
        ...


Decision = Literal["auto_approve", "review", "reject"]


class ApprovalPolicy(Protocol):
    """Decides which candidates need a reviewer.

    The demo sends every candidate to review; the score's "easy approve" mark is a label, never a decision. An
    automatic tier is meant to require every one of: verified LGBTQ+ evidence (quote checked on the page), the
    candidate's own page confirmed by a ``Verifier``, at least two independent sources, inside the search area, valid
    dates, and no match in the ``KnownSet``; plus a sampled spot check by a reviewer. Thresholds are set from the
    accuracy measured while reviewers decide everything.
    """

    def decide(self, candidate: Prepared, *, verified: bool, known: KnownListing | None) -> Decision: ...


# Commands that the CLI lists but does not run yet, with what they will do.
PLANNED_COMMANDS = {
    "monitor": "re-check known Travel Gay listings for changes and propose updates (ChangeMonitor)",
    "newsletters": "read newsletters received by email and extract their events (NewsletterSource)",
}
