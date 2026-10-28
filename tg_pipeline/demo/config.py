"""Run parameters, read from a TOML file and validated before anything is called.

Secrets never live here: keys come from ``.env`` (see ``tg_pipeline.settings``). Every limit below is enforced by the
model, so a typo or an out-of-range value stops the run before the first paid call, and command-line overrides
(``--budget``, ``--flow``...) are validated the same way.
"""

import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from tg_pipeline.domain.enums import Flow, VenueType
from tg_pipeline.pipelines.discovery import CityRequest

FOLDER = Path(__file__).resolve().parents[2]  # tg-demo-pipeline/
DEFAULT_CONFIG = FOLDER / "config.toml"


class RunConfig(BaseModel):
    """The ``[run]`` table: what to search for, where, and the spending cap."""

    model_config = ConfigDict(validate_assignment=True, extra="forbid")  # overrides are checked, typos are rejected

    flow: Literal["event", "venue"] = "event"
    country: str = Field(pattern=r"^[A-Za-z]{2}$", description="ISO 3166-1 alpha-2 code.")
    country_name: str = Field(min_length=1, description="English name, used in the search queries.")
    # Events only: Exa returns pages published in the last N days, and events up to N days ahead get the full date
    # score (later ones are kept with a lower score). Venue runs ignore it.
    window_days: int = Field(default=60, ge=1, le=365)
    # Venues only: three queries per type; empty means all ten types.
    venue_types: list[VenueType] = Field(default_factory=list[VenueType])
    # Restrict the run to some providers by name; empty means every provider that has a key and accepted terms.
    providers: list[str] = Field(default_factory=list[str])
    # Hard cap for the whole run (every city, both passes). Each paid call reserves its worst case first and is refused
    # if that does not fit, so the cap holds before the call is made, not after.
    budget_usd: float = Field(default=1.0, gt=0, le=10)
    # Half the side of the square search area around each city centre (see domain/geo.py ``BoundingBox.around``).
    radius_km: float = Field(default=15.0, gt=0, le=100)
    # Read each event page for its picture URLs (robots.txt honoured, nothing downloaded).
    event_pictures: bool = True
    output_dir: str = "runs"


class ExpansionConfig(BaseModel):
    """The ``[expansion]`` table: the second pass of queries written by the model (see expansion.py)."""

    model_config = ConfigDict(validate_assignment=True, extra="forbid")

    enabled: bool = True
    always: bool = False  # expand every city, thin or not (also ``--expand``): to evaluate the queries
    min_candidates: int = Field(default=15, ge=0)  # a city that keeps fewer candidates than this gets a second pass
    max_queries: int = Field(default=8, ge=1, le=20)
    languages: list[str] = Field(default_factory=list[str])  # local languages (ISO 639-1), e.g. ["th"]
    platforms: list[str] = Field(default_factory=list[str])  # social platforms to name, e.g. ["Instagram"]
    axes: list[str] = Field(default_factory=list[str])  # the directions the model may explore


class PosterConfig(BaseModel):
    """The ``[poster]`` table: reading images with a vision model (see posters.py)."""

    model_config = ConfigDict(extra="forbid")

    folder: str = "posters"
    model_id: str = "google.gemma-3-12b-it"
    base_url: str | None = None  # Chat Completions endpoint; defaults to AWS_BEDROCK_OPENAI_URL from .env
    # Bedrock pricing page, US regions, read on 2026-10-26.
    input_usd_per_1m_tokens: float = Field(default=0.09, ge=0)
    output_usd_per_1m_tokens: float = Field(default=0.29, ge=0)
    max_output_tokens: int = Field(default=2048, ge=256, le=8192)


class ExtensionConfig(BaseModel):
    """Settings of an extension point that is designed but not built (see extensions.py).

    The table is read and kept so the file can already hold it; ``enabled = true`` makes the run report the extension
    as skipped ("not implemented"), it never changes what the run does.
    """

    model_config = ConfigDict(extra="allow")

    enabled: bool = False


class DemoConfig(BaseModel):
    """The whole configuration file."""

    model_config = ConfigDict(extra="forbid")

    run: RunConfig
    cities: list[CityRequest] = Field(min_length=1)
    expansion: ExpansionConfig = Field(default_factory=ExpansionConfig)
    poster: PosterConfig = Field(default_factory=PosterConfig)
    socialcrawl: ExtensionConfig = Field(default_factory=ExtensionConfig)
    newsletters: ExtensionConfig = Field(default_factory=ExtensionConfig)
    monitor: ExtensionConfig = Field(default_factory=ExtensionConfig)
    known_set: ExtensionConfig = Field(default_factory=ExtensionConfig)

    @property
    def flow(self) -> Flow:
        return Flow(self.run.flow)

    def extensions_requested(self) -> dict[str, ExtensionConfig]:
        """The extension tables switched on in the file, by name."""
        tables = {
            "socialcrawl": self.socialcrawl,
            "newsletters": self.newsletters,
            "monitor": self.monitor,
            "known_set": self.known_set,
        }
        return {name: table for name, table in tables.items() if table.enabled}


def load_config(path: Path) -> DemoConfig:
    """Read and validate a configuration file; relative folders in it are taken from the folder it sits in."""
    with path.open("rb") as handle:
        config = DemoConfig.model_validate(tomllib.load(handle))
    base = path.resolve().parent
    config.run.output_dir = str(base / config.run.output_dir)
    config.poster.folder = str(base / config.poster.folder)
    return config
