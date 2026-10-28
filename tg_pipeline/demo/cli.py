"""Command line: ``python -m tg_pipeline <command>``, run from the tg-demo-pipeline folder.

    discover --dry-run     the providers, the queries and the worst-case cost; calls nothing, costs nothing
    discover               a real run: paid API calls within the budget, report written to [run] output_dir
    poster --dry-run       the images that would be read and the most they could cost
    poster                 read the images in [poster] folder with the vision model

Overrides (validated like the file): ``--config``, ``--flow``, ``--budget``, ``--expand`` / ``--no-expand``.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx

from tg_pipeline.demo.config import DEFAULT_CONFIG, DemoConfig, load_config
from tg_pipeline.demo.dry_run import dry_run
from tg_pipeline.demo.extensions import PLANNED_COMMANDS
from tg_pipeline.demo.kit import build_kit
from tg_pipeline.demo.pipeline import run_city
from tg_pipeline.demo.posters import read_posters
from tg_pipeline.demo.report import dropped_of, rows_of, summarize, write_report
from tg_pipeline.logging import configure_logging
from tg_pipeline.settings import DemoSettings


async def discover(config: DemoConfig, *, dry: bool) -> int:
    settings = DemoSettings()
    today = datetime.now(UTC).date()
    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
        kit = build_kit(config, settings, client)
        if dry:
            dry_run(config, kit, settings, today)
            return 0
        if not kit.providers.search and not kit.providers.venue:
            print(f"No provider can run: {kit.providers.skipped}", file=sys.stderr)
            return 1
        started = datetime.now(UTC)
        print(f"Discovering {config.flow.value}s in {len(config.cities)} city(ies), budget {config.run.budget_usd} USD")
        cities = [await run_city(kit, config, request, today) for request in config.cities]
    summary = summarize(config, kit, cities, started)
    folder = write_report(config, summary, rows_of(cities, today), started, dropped_of(cities, today))
    print(f"\n{summary.status}: {summary.candidates} candidates, {summary.cost_usd} USD")
    print(f"Cost by provider: {summary.cost_by_provider}")
    print(f"Report: {(folder / 'report.html').resolve()}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tg_pipeline", description="Run the discovery pipeline.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="TOML settings file (default: config.toml)")
    commands = parser.add_subparsers(dest="command", required=True)
    find = commands.add_parser("discover", help="search the cities in the config and write a report")
    find.add_argument("--dry-run", action="store_true", help="print the plan and its worst-case cost, call nothing")
    find.add_argument("--flow", choices=["event", "venue"], help="override [run] flow")
    find.add_argument("--budget", type=float, help="override [run] budget_usd")
    expand = find.add_mutually_exclusive_group()
    expand.add_argument("--expand", action="store_true", help="run query expansion on every city, thin or not")
    expand.add_argument("--no-expand", action="store_true", help="skip query expansion")
    read = commands.add_parser("poster", help="read the images in [poster] folder with a vision model")
    read.add_argument("--dry-run", action="store_true", help="list the images and the most they could cost")
    read.add_argument("--budget", type=float, help="override [run] budget_usd")
    for name, what in PLANNED_COMMANDS.items():
        commands.add_parser(name, help=f"planned: {what}")
    args = parser.parse_args(argv)

    configure_logging("WARNING")  # secrets are masked in every log line (tg_pipeline/logging.py)
    config = load_config(args.config)
    if args.command in PLANNED_COMMANDS:
        print(f"'{args.command}' is an extension point, not built in this demo: {PLANNED_COMMANDS[args.command]}.")
        return 2
    if args.budget is not None:
        config.run.budget_usd = args.budget
    if args.command == "poster":
        return asyncio.run(read_posters(config, dry=args.dry_run))
    if args.flow:
        config.run.flow = args.flow
    if args.no_expand:
        config.expansion.enabled = False
    if args.expand:
        config.expansion.enabled = config.expansion.always = True
    return asyncio.run(discover(config, dry=args.dry_run))
