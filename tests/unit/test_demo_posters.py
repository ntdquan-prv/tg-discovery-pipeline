"""Poster reading: one image to the vision model, its answer parsed and each quote checked, offline (HTTP mocked)."""

import json
from datetime import date
from pathlib import Path

import httpx
import pytest
import respx

from tests.pipeline_builders import NOW, TODAY
from tg_pipeline.demo.config import DemoConfig, PosterConfig
from tg_pipeline.demo.posters import ImageResult, read_image, write_poster_report
from tg_pipeline.pipelines.common.budget import Budget
from tg_pipeline.providers.base import PriceSpec
from tg_pipeline.providers.metering import MeteredHttp

URL = "https://bedrock-mantle.test/v1/chat/completions"
READING = {
    "kind": "event poster",
    "language": "en",
    "text_on_image": "DRAG NIGHT\nFRI 31.10 · 22:00\nRainbow Bar, 1 Main Street",
    "events": [
        {"name": "Drag Night", "date_text": "FRI 31.10", "start_time": "22:00", "quote": "DRAG NIGHT"},
        {"name": "Bingo", "quote": "Bingo every Tuesday"},  # not on the image: the check must catch it
    ],
}


def _answer(message: dict[str, object]) -> httpx.Response:
    usage = {"prompt_tokens": 1_000, "completion_tokens": 200}
    return httpx.Response(200, json={"choices": [{"message": message}], "usage": usage})


def _image(tmp_path: Path) -> Path:
    path = tmp_path / "drag-night.png"
    path.write_bytes(b"\x89PNG not a real picture")
    return path


async def _read(path: Path) -> ImageResult:
    async with httpx.AsyncClient() as client:
        price = PriceSpec(unit="token", usd_per_unit=0.0, verified_on=date(2026, 10, 26), source_url="https://x.test")
        http = MeteredHttp("vision:test", price, client, Budget(1.0))
        return await read_image(http, URL, "token", PosterConfig(), path, TODAY)


@respx.mock
async def test_an_image_is_sent_inline_and_each_quote_is_checked_against_the_text_copied_from_it(
    tmp_path: Path,
) -> None:
    call = {"function": {"name": "emit_reading", "arguments": json.dumps(READING)}}
    route = respx.post(URL).mock(return_value=_answer({"tool_calls": [call]}))

    result = await _read(_image(tmp_path))

    assert result.error is None
    assert result.quotes_found == [True, False]
    assert result.cost_usd == pytest.approx(1_000 * 0.09 / 1e6 + 200 * 0.29 / 1e6)
    request: httpx.Request = route.calls.last.request
    sent = json.loads(request.content)
    assert sent["model"] == "google.gemma-3-12b-it"
    assert "tools" not in sent  # Gemma on Bedrock never sees them: the JSON shape is in the instructions instead
    assert "Answer with one JSON object" in sent["messages"][0]["content"][0]["text"]
    assert sent["messages"][0]["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


@respx.mock
async def test_a_reading_written_as_text_instead_of_a_function_call_is_still_used(tmp_path: Path) -> None:
    respx.post(URL).mock(return_value=_answer({"content": f"Here it is:\n```json\n{json.dumps(READING)}\n```"}))

    result = await _read(_image(tmp_path))

    assert result.error is None
    assert result.quotes_found == [True, False]


@respx.mock
async def test_an_answer_without_a_reading_is_reported_not_raised(tmp_path: Path) -> None:
    respx.post(URL).mock(return_value=_answer({"content": "This poster shows a drag night at a bar."}))

    result = await _read(_image(tmp_path))

    assert "without a JSON object" in str(result.error)
    assert "drag night at a bar" in str(result.error)  # what the model said, to see why it failed


@respx.mock
async def test_the_poster_report_shows_each_image_and_its_events(tmp_path: Path) -> None:
    call = {"function": {"name": "emit_reading", "arguments": json.dumps(READING)}}
    respx.post(URL).mock(return_value=_answer({"tool_calls": [call]}))
    result = await _read(_image(tmp_path))
    config = DemoConfig.model_validate(
        {
            "run": {"country": "ZZ", "country_name": "Testland", "output_dir": str(tmp_path / "out")},
            "cities": [{"name": "Testville", "timezone": "Etc/UTC"}],
        }
    )

    folder = write_poster_report(config, [result], NOW)

    page = (folder / "report.html").read_text(encoding="utf-8")
    assert "Drag Night" in page
    assert "NO: Bingo every Tuesday" in page
    assert json.loads((folder / "readings.json").read_text(encoding="utf-8"))[0]["quotes_found"] == [True, False]
