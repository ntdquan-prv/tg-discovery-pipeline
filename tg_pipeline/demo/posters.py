"""Reading event posters, venue adverts and letters saved as images, with a vision model.

Every image in ``[poster] folder`` is sent to a vision model (Gemma 3 12B on Bedrock, through the OpenAI-compatible
Chat Completions API; Gemma has no Responses API). The model first transcribes all the text on the image, then lists
the events it announces. The code then checks each event's quote against that transcription, the same rule the web
extractor applies to page text: a quote the model cannot point to in its own transcription is flagged.

Why the expected JSON is in the instructions rather than in a function definition: Gemma on Bedrock ignores the
``tools`` field of a Chat Completions request, so the answer is parsed from the text and validated against
``ImageReading`` instead. A model that honours tools can use the same schema through ``llm.schemas.tool_schema``.

This command is separate from ``discover``: in the target design its output feeds the same merge and scoring as the
web pipeline (an image is one more source).
"""

import asyncio
import base64
import html
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, Field, ValidationError

from tg_pipeline.demo.config import DemoConfig, PosterConfig
from tg_pipeline.demo.report import html_table
from tg_pipeline.llm.bedrock_responses import TokenPrice
from tg_pipeline.pipelines.common.budget import Budget
from tg_pipeline.pipelines.common.extractor import quote_in_page
from tg_pipeline.providers.base import BudgetExceededError, PriceSpec, ProviderError
from tg_pipeline.providers.metering import MeteredHttp
from tg_pipeline.settings import DemoSettings

IMAGE_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
MAX_IMAGE_BYTES = 3_750_000  # Bedrock's image limit; larger files are skipped, not resized
VISION_INPUT_ESTIMATE_TOKENS = 2_000  # instructions + one image, for the budget reservation; real usage is billed
ANSWER_PREVIEW_CHARS = 200  # how much of a failed answer is kept in the error, to see what the model said


class SeenEvent(BaseModel):
    name: str = Field(description="The event's name as written on the image.")
    date_text: str | None = Field(default=None, description="The date exactly as written on the image.")
    start_date: str | None = Field(
        default=None, description="YYYY-MM-DD only if the day, month and year are clear; otherwise null."
    )
    start_time: str | None = Field(default=None, description="Start time as HH:MM (24-hour), if shown.")
    venue: str | None = Field(default=None, description="Venue name, if shown.")
    address: str | None = Field(default=None, description="Street address, if shown.")
    city: str | None = Field(default=None, description="City, if shown.")
    organiser: str | None = Field(default=None, description="Promoter or organiser, if shown.")
    price: str | None = Field(default=None, description="Price or entry as written, if shown.")
    link: str | None = Field(default=None, description="Website, ticket link or @handle shown on the image.")
    lgbtq_signal: str | None = Field(
        default=None, description="Words on the image that show it is LGBTQ+ (e.g. 'gay', 'queer', 'drag'), as written."
    )
    quote: str = Field(description="Text copied exactly from the image that names or describes this event.")


class ImageReading(BaseModel):
    kind: Literal["event poster", "venue advert", "newsletter or letter", "other"]
    language: str = Field(description="ISO 639-1 code of the main language on the image.")
    text_on_image: str = Field(description="All the text on the image, copied exactly as written, top to bottom.")
    events: list[SeenEvent] = Field(default_factory=list[SeenEvent], description="Events the image announces.")


VISION_INSTRUCTIONS = """\
You read promotional images for an LGBTQ+ travel guide: event posters, venue adverts, and newsletters or letters saved \
as images. First copy all the text on the image exactly as written, in its own language and script. Then list every \
event the image announces. Use only what the image shows: never guess a date, year, venue or price that is not on it, \
and use null for anything not shown. The quote of each event must be copied from the image.

Answer with one JSON object and nothing else, in this shape:
{
  "kind": "event poster" | "venue advert" | "newsletter or letter" | "other",
  "language": "ISO 639-1 code of the main language on the image",
  "text_on_image": "all the text on the image, as written, top to bottom",
  "events": [
    {
      "name": "the event's name as written",
      "date_text": "the date exactly as written, or null",
      "start_date": "YYYY-MM-DD only if day, month and year are all clear, else null",
      "start_time": "HH:MM (24-hour) or null",
      "venue": "venue name or null",
      "address": "street address or null",
      "city": "city or null",
      "organiser": "promoter or organiser or null",
      "price": "price or entry as written, or null",
      "link": "website, ticket link or @handle shown, or null",
      "lgbtq_signal": "words on the image that show it is LGBTQ+ (gay, queer, drag...), or null",
      "quote": "text copied exactly from the image that names this event"
    }
  ]
}"""


@dataclass(slots=True)
class ImageResult:
    file: Path
    reading: ImageReading | None = None
    quotes_found: list[bool] = field(default_factory=list[bool])  # one per event: is its quote in the transcription?
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    error: str | None = None


def find_images(folder: Path) -> tuple[list[Path], list[str]]:
    """The images to read, and the files skipped (with why)."""
    images: list[Path] = []
    skipped: list[str] = []
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        if path.suffix.lower() not in IMAGE_TYPES:
            continue
        if path.stat().st_size > MAX_IMAGE_BYTES:
            skipped.append(f"{path.name}: larger than {MAX_IMAGE_BYTES // 1_000_000} MB, resize it first")
            continue
        images.append(path)
    return images, skipped


async def read_image(
    http: MeteredHttp, url: str, token: str, poster: PosterConfig, path: Path, today: date
) -> ImageResult:
    """Send one image to the vision model and check its answer."""
    result = ImageResult(path)
    price = TokenPrice(poster.input_usd_per_1m_tokens, poster.output_usd_per_1m_tokens)
    picture = base64.b64encode(await asyncio.to_thread(path.read_bytes)).decode("ascii")
    body = {
        "model": poster.model_id,
        "max_tokens": poster.max_output_tokens,
        "messages": [  # one user message: Gemma has no system role of its own
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"{VISION_INSTRUCTIONS}\n\nToday is {today.isoformat()}."},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{IMAGE_TYPES[path.suffix.lower()]};base64,{picture}"},
                    },
                ],
            },
        ],
    }
    started = time.perf_counter()
    try:
        response, call = await http.request(
            "POST",
            url,
            endpoint="chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json=body,
            estimated_cost_usd=price.cost(VISION_INPUT_ESTIMATE_TOKENS, poster.max_output_tokens),
            cost_from=lambda r: price.cost(*ChatAnswer.model_validate(r.json()).tokens),
        )
        answer = ChatAnswer.model_validate(response.json())
        result.tokens_in, result.tokens_out = answer.tokens
        result.cost_usd = call.cost_usd
        result.reading = ImageReading.model_validate(answer.json_object())
    except (ProviderError, BudgetExceededError, ValidationError, ValueError) as error:
        result.error = f"{type(error).__name__}: {error}"[:300]
    result.seconds = round(time.perf_counter() - started, 1)
    if result.reading is not None:
        text = result.reading.text_on_image
        result.quotes_found = [quote_in_page(event.quote, text) for event in result.reading.events]
    return result


class _Function(BaseModel):
    name: str = ""
    arguments: str = ""


class _ToolCall(BaseModel):
    function: _Function = Field(default_factory=_Function)


class _Message(BaseModel):
    content: str | None = None
    tool_calls: list[_ToolCall] | None = None


class _Choice(BaseModel):
    message: _Message = Field(default_factory=_Message)


class _Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0


class ChatAnswer(BaseModel):
    """The parts of a Chat Completions answer this module reads."""

    choices: list[_Choice] = Field(default_factory=list[_Choice])
    usage: _Usage = Field(default_factory=_Usage)

    @property
    def tokens(self) -> tuple[int, int]:
        return self.usage.prompt_tokens, self.usage.completion_tokens

    def json_object(self) -> object:
        """The JSON object the model wrote: in a function call if it made one, else in its text (fences allowed)."""
        message = self.choices[0].message if self.choices else _Message()
        content = next((call.function.arguments for call in message.tool_calls or []), message.content or "")
        start, end = content.find("{"), content.rfind("}")
        preview = " ".join(content.split())[:ANSWER_PREVIEW_CHARS]  # what the model said, to see why it failed
        if start == -1 or end <= start:
            msg = f"the model answered without a JSON object: {preview!r}"
            raise ValueError(msg)
        try:
            return json.loads(content[start : end + 1])
        except json.JSONDecodeError as error:
            msg = f"the model's JSON is broken ({error.msg}): {preview!r}"
            raise ValueError(msg) from error


async def read_posters(config: DemoConfig, *, dry: bool) -> int:
    poster = config.poster
    folder = Path(poster.folder)
    images, skipped = find_images(folder)
    for reason in skipped:
        print(f"  skipped {reason}")
    if not images:
        print(f"No image to read in {folder} ({', '.join(IMAGE_TYPES)}).")
        return 1
    price = TokenPrice(poster.input_usd_per_1m_tokens, poster.output_usd_per_1m_tokens)
    most = price.cost(VISION_INPUT_ESTIMATE_TOKENS, poster.max_output_tokens)
    print(f"{len(images)} image(s) in {folder}, model {poster.model_id}, at most about {most * len(images):.4f} USD")
    if dry:
        for path in images:
            print(f"  {path.name}  ({path.stat().st_size // 1024} KB)")
        return 0

    settings = DemoSettings()
    token, base = settings.aws_bedrock_api_token, poster.base_url or settings.aws_bedrock_openai_url
    if token is None or not base:
        print("Set AWS_BEDROCK_API_TOKEN and AWS_BEDROCK_OPENAI_URL in .env (or [poster] base_url).", file=sys.stderr)
        return 1
    budget = Budget(config.run.budget_usd)
    today, started = datetime.now(UTC).date(), datetime.now(UTC)
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
        http = MeteredHttp(
            f"vision:{poster.model_id}",
            PriceSpec(
                unit="token",
                usd_per_unit=0.0,  # billed per token: the real cost is read from each answer's usage
                verified_on=date(2026, 10, 26),
                source_url="https://aws.amazon.com/bedrock/pricing/",
                notes="Gemma 3 12B: 0.09 / 0.29 USD per 1M input / output tokens in US regions",
            ),
            client,
            budget,
            timeout_s=120.0,
            max_concurrency=2,
            retry_timeouts=False,
        )
        url = f"{base.rstrip('/')}/chat/completions"
        results = await asyncio.gather(
            *(read_image(http, url, token.get_secret_value(), poster, path, today) for path in images)
        )
    for result in results:
        events = len(result.reading.events) if result.reading else 0
        print(f"  {result.file.name}: {result.error or f'{events} event(s)'}, {result.cost_usd:.5f} USD")
    out = write_poster_report(config, results, started)
    print(f"\n{len(images)} image(s) read for {budget.spent_usd:.4f} USD")
    print(f"Report: {(out / 'report.html').resolve()}")
    return 0


def write_poster_report(config: DemoConfig, results: Sequence[ImageResult], started: datetime) -> Path:
    folder = Path(config.run.output_dir) / f"{started:%Y%m%d-%H%M%S}-poster"
    folder.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "file": result.file.name,
            "reading": result.reading.model_dump() if result.reading else None,
            "quotes_found": result.quotes_found,
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
            "cost_usd": result.cost_usd,
            "seconds": result.seconds,
            "error": result.error,
        }
        for result in results
    ]
    (folder / "readings.json").write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    sections = "".join(_poster_section(result) for result in results)
    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Poster reading</title>
<style>
body {{ font-family: system-ui, sans-serif; margin: 24px; color: #14213d; }}
section {{ display: flex; gap: 24px; border-top: 1px solid #dcdde0; padding: 16px 0; }}
img {{ width: 320px; height: auto; border: 1px solid #dcdde0; }}
table {{ border-collapse: collapse; font-size: 14px; }}
th, td {{ border: 1px solid #dcdde0; padding: 4px 8px; text-align: left; vertical-align: top; }}
th {{ background: #e9eef5; }}
pre {{ white-space: pre-wrap; background: #f6f5f1; padding: 8px; }}
</style></head><body>
<h1>Poster reading · {html.escape(config.poster.model_id)}</h1>
<p>Each image was read by the model; "quote on image" says whether the event's quote is in the text it transcribed.</p>
{sections}
</body></html>
"""
    (folder / "report.html").write_text(page, encoding="utf-8")
    return folder


def _poster_section(result: ImageResult) -> str:
    image = f'<img src="{result.file.resolve().as_uri()}" alt="{html.escape(result.file.name)}">'
    usage = f"{result.tokens_in} tokens in, {result.tokens_out} out, {result.cost_usd:.5f} USD, {result.seconds} s"
    if result.reading is None:
        body = f"<p><b>Not read:</b> {html.escape(result.error or 'no answer')}</p>"
    else:
        reading = result.reading
        head = ["Name", "Date (as written)", "Date", "Time", "Venue", "Address", "Organiser", "Price", "Link", "LGBTQ+"]
        rows = [
            [
                *(e.name, e.date_text, e.start_date, e.start_time, e.venue, e.address, e.organiser, e.price, e.link),
                e.lgbtq_signal,
                f"{'yes' if found else 'NO'}: {e.quote}",
            ]
            for e, found in zip(reading.events, result.quotes_found, strict=True)
        ]
        events = html_table([*head, "Quote on image"], [[value or "" for value in row] for row in rows])
        all_text = html.escape(reading.text_on_image)
        body = (
            f"<p><b>{html.escape(reading.kind)}</b> · language {html.escape(reading.language)}</p>"
            f"{events if reading.events else '<p>No event found.</p>'}"
            f"<details><summary>All text on the image</summary><pre>{all_text}</pre></details>"
        )
    return f"<section>{image}<div><h2>{html.escape(result.file.name)}</h2><p>{usage}</p>{body}</div></section>"
