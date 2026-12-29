# JobAggregator

A local-first job inventory and screening dashboard built in Python with Tkinter and SQLite. Designed around Israel-located vacancies, with separate categories for remote eligibility, ambiguous geography and worldwide archives.

## Features

- Source connectors and employer-feed watchers with bounded requests and observable collection states.
- Deduplication by exact identifiers or canonical URLs, retaining source provenance.
- Full job descriptions, incremental collection, closure checks and non-destructive history.
- Deterministic shortlist filters and optional locally hosted Qwen 4B ranking, with source-backed evidence and a selective weighted second pass.
- Transparent score and eligibility views; no automatic application submission.
- Optional read-only Gmail intake for LinkedIn notifications, staged separately from verified job inventory.

## Offline quick start

Python 3.12+ with Tkinter on Windows is recommended. The bundled JSON fixtures are fictional. Run from this directory:

    python -B aggregator.py --db data/fixture.sqlite3 run
    python -B aggregator.py --db data/fixture.sqlite3 stats
    python -B dashboard.py --db data/fixture.sqlite3
    python -B -m unittest discover

The demo database stays separate from the operational database. No live data, real candidate details, OAuth credentials or historical ranking results are shipped.

## Optional candidate configuration

The included candidate_profile.example.json contains fictional sample data. Copy it to the ignored data/candidate_profile.json and replace the example facts with your own verified facts before using AI ranking for real decisions. Do not commit this file. The current ranking rules are an entry-level CS/software preset, not a universal eligibility classifier; customize the role and requirements rules for different applicants. The optional local model requires Ollama and the expected pinned Qwen 4B model. No cloud model is required. The ranker is advisory, not an eligibility or accuracy guarantee.

## Real sources and privacy

The default operational database is data/jobs.sqlite3, ignored by Git. Start with the offline demonstration; only use external collection after reviewing provider access policy, exact scope and rate limits. Automatic live collection controls are disabled unless JOBAGGREGATOR_LIVE=1 is set explicitly. A live operational dashboard can enable recurring watchers; establish appropriate permissions before enabling it. Partial or blocked collection does not represent complete market coverage. Source links are retained; a missing listing alone is not proof that an employer closed the job. See FreeHire's API documentation and terms and Remotive's API documentation before enabling either provider.

Optional Gmail integration requires your own Google Cloud desktop OAuth credentials and the read-only Gmail scope. Tokens are stored outside the repository in the current user's local application-data directory. Do not commit OAuth clients, tokens, resumes, databases, logs, email contents or ranking outputs. Fixtures are synthetic; live vacancy data is not redistributed with this repository.

## Project layout

- aggregator.py, sources_live.py: normalization, inventory and source collection
- israel_inventory.py, incremental.py, descriptions.py, job_status.py: geography, changes, descriptions and status
- priority_*.py: employer feed connectors and scheduling
- career_filters.py, ai_rank.py, ai_corrections.py, weighted_rank.py: screening and optional local ranking
- dashboard.py: desktop UI
- test_*.py, fixtures/: offline tests and fictional input
