"""Credentials and switches, read from the environment and from ``.env`` in the working directory.

Run the demo from the ``tg-demo-pipeline`` folder so that its own ``.env`` is the one read. Every value is optional: a
provider whose key is missing is skipped and the run reports why, it is never called without one. Run parameters
(cities, budget, radius...) live in ``config.toml``, never here, and keys never live in ``config.toml``.
"""

from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class ProviderSettings(BaseSettings):
    """API keys and endpoints for the LLM and the search providers; every value is optional.

    A provider whose key is missing is skipped rather than failing the run.
    """

    # An empty ``KEY=`` line in .env means "not configured", not "configured with an empty secret".
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore", env_ignore_empty=True)

    # LLM used by the shared extractor (Bedrock, OpenAI-compatible Responses API). The base URL must match the
    # model's path prefix: ``/v1`` for gpt-oss, ``/openai/v1`` for gpt-5.x.
    aws_bedrock_api_token: SecretStr | None = None
    aws_bedrock_openai_url: str | None = None
    extractor_model_id: str = "openai.gpt-oss-120b"
    # List prices, not verified on the vendor's page.
    extractor_input_usd_per_1m_tokens: float = 0.15
    extractor_output_usd_per_1m_tokens: float = 0.60
    # Reasoning models spend output tokens thinking; "none" omits the parameter if the endpoint rejects it.
    extractor_reasoning_effort: Literal["low", "medium", "high", "none"] = "low"
    extractor_max_output_tokens: int = 8192
    # Per-call timeout. A batch of pages takes 30 to 100+ s with gpt-oss on Bedrock; a timed-out call is not retried
    # and its pages are skipped.
    extractor_timeout_s: float = Field(default=240.0, ge=10, le=900)
    # Debugging: log the first N characters of each page sent to the model (0 = off). Page text is third-party content
    # that is otherwise never kept.
    log_page_text_chars: int = Field(default=0, ge=0, le=6000)
    # gpt-oss on Bedrock only accepts ``auto``; turn this on for a model that can be made to call the named function.
    extractor_forced_tool_choice: bool = False

    exa_api_key: SecretStr | None = None
    serpapi_api_key: SecretStr | None = None

    # Nominatim and the public Overpass instances require a User-Agent that identifies the application.
    nominatim_user_agent: str | None = None


class DemoSettings(ProviderSettings):
    """The provider settings plus the two governance switches, which belong to the project owner, not the operator."""

    # Vendors whose terms the project owner accepted, comma-separated. A provider flagged ``requires_acceptance`` in
    # providers/registry.py (SerpApi) is not built until it is named here.
    accepted_terms: str = ""
    # Keep the phone, opening hours, description and price that Google shows (via SerpApi). Off by default: Google's
    # terms do not allow storing them, so Google-derived drafts keep only names, addresses, coordinates, URLs and ids.
    keep_google_details: bool = False

    @property
    def accepted(self) -> frozenset[str]:
        return frozenset(name.strip() for name in self.accepted_terms.split(",") if name.strip())
