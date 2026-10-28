"""Orchestration of a discovery run from the command line.

Read in this order:

    pipeline.py    the run for one city, step by step (locate, plan, search and read, merge and score, expand)
    expansion.py   the second pass: search queries written by the model
    kit.py         what a run calls out to (providers, model, geocoder), all spending from one budget
    config.py      the run parameters (config.toml), validated
    report.py      report.html, candidates.csv, candidates.json, run.json
    dry_run.py     the plan and its worst-case cost, without calling anything
    posters.py     reading event posters and letters with a vision model
    extensions.py  the extension points: what is planned and the contract each one plugs into
    cli.py         the command line
"""
