# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

RoCompanyCheck is a private Telegram bot (only `ALLOWED_USER_IDS` can use it) that checks Romanian companies from public sources. The repository is public. The package is `company_check` and the command is `company-check`.

## Commands

The app runs in the conda environment `telegram-bot` (Python 3.12), and only Postgres runs in Docker.

```bash
pip install -e ".[dev]"
docker compose up -d --wait              # Postgres 16 on 127.0.0.1:5434

pytest -q -n 4                           # all tests
pytest tests/test_views.py -k table      # one file, or some of its tests
ruff check . && ruff format --check .

company-check bot                        # run the bot until Ctrl+C
company-check find "NAME"                # name search in the imported registry
company-check check CUI --details        # one report in the terminal; --lang ro|en, --force skips the cache
company-check import-onrc                # trade registry, about 6 minutes and 1.1 GB
company-check import-contracts           # public contracts (SEAP) since Q4 2024, about 130 MB
company-check import-eu-funds            # EU-funded projects of 2014-2020, about 12 MB; needs the registry
company-check import-sanctions           # EU sanctions list, about 35 MB
company-check import-balances            # balance sheets of 2008-2025 and industries, about 6 minutes and 1.2 GB
company-check graph > docs/graph.md      # after any change to the workflow in graph.py
```

- Database tests are **skipped, not failed**, when Postgres or `.env` is missing, for example in a new git worktree. Before trusting a run, check that its last line does not mention `skipped`.
- Tests use the database `company_check_test` (one for each xdist worker) and drop its tables. They never touch the real one, use fakes for Telegram, Claude and the sources (`tests/fakes.py`, `tests/facts.py`), and must stay offline.
- A real check costs about 1 cent in Claude usage on Amazon Bedrock.
- Only one process can poll with a bot token, so a second `company-check bot` stops with an error.

## Architecture

One check is a LangGraph workflow (`graph.py`, drawn in `docs/graph.md`): `company` looks the CUI up at ANAF and ends early if there is no such legal entity; all the other sources run in parallel; the subgraph `figures` reads the balance sheets and has Claude describe them (`summarize` and `verify` loop at most twice) while the courts are still searched; `flags` applies the fixed rules; `compose` joins the sentences.

- **Always run it through `report.build_report`**, which handles the cache, the daily limit and saving, and keeps LangSmith tracing off. Invoking the graph directly could send report data to a third party.
- `Deps` (`graph.py`) carries the HTTP client, pool, Claude client, settings and clock. Tests replace them there.
- If the courts take longer than 2 s, `build_report` hands a preliminary report (`Report.pending`) to `on_preliminary`. It is never stored, has no risk level and never says that there are no flags. A late or unanswered edit of it must not cover the final report, which then goes out as a new message.
- `risk.py` gives the level of insolvency risk from the newest balance sheets. Its points and limits were measured on past insolvencies and the texts quote the measured frequencies: change neither without measuring again. `Report.comparison` (the industry, `balances.fetch_industry`) and `compare.py` (companies side by side) are not sources. Rules, summary, Claude and watches see none of these.
- Sources (`sources/`) return a `SourceResult` made of `Fact`s with stable IDs, a URL and dates. `contracts`, `tenders` and `eu_funds` have no facts but `awards` or `projects`, which rules, summary and watches do not see. Sources report failure as `status="failed"` or `partial=True` rather than raising. `rules.py` turns facts into flags.
- `anaf_financials` keeps the three newest years, asked live, in `facts`. Earlier ones are in `older`, for the user only: rules, watches and Claude never see them. `sources/balances.py` reads them from the import, and asks ANAF for a year from 2019 on that the files lack. A year in `older.missing` could not be checked, which is not the same as a year without a balance sheet.
- `models.py` lists the sources: `SOURCES` (all), `WATCHED_SOURCES` (followed by watches), `IMPORTED_SOURCES` (later sources read from an import, so not `registry`: a partial result of theirs does not shorten the reuse of a report) and `FLAG_SOURCES` (can raise a flag). A new source goes into each list it belongs to, into `graph._FETCHING`, and into `texts.py` as `source.<name>`; `presentation._SINGULAR` needs it if its Romanian name is singular. A stored report that lacks a source says so and is not reused.
- A new imported dataset also needs a lock and a look id in `db.py` and a time limit in `updates.Dataset`. `onrc_look` holds only the registry's row, because released versions read it without a filter; the others use `dataset_look`. A new live source goes through `common.request_live`, so that it cannot delay a check for long.
- `sources/onrc.py`, `sources/seap.py`, `sources/funds.py`, `sources/sanctions.py` and the import in `sources/balances.py` are different: they import published files into Postgres, each in one transaction that replaces the old data at the end. `updates.py` does this in the background of the running bot, on a schedule for each dataset, and an advisory lock for each keeps two imports apart.
- The value of a public contract must never be added up: each partner has the full value, and a framework states a maximum that its later contracts repeat.
- `watch.py` rechecks watched companies daily. It compares with its own stored baseline and its memory of court cases, not with the report cache.
- Presentation is shared by three outputs: `presentation.py` and `details.py` feed the command line, the PDF (`pdf.py`) and the chat (`views.py` for reports, `messages.py` for everything else and for sending). All user-facing text is in `texts.py`, in Romanian and English.
- A chat report is one message that is edited in place as sections open. Most sections are Telegram HTML lines; Finances is a `messages.Rich` message, because only rich messages can contain tables. Sending and editing must handle both.

## Rules that must hold

- **Claude receives only financial figures**: no company name, no names of people, no text from a source. It describes the figures through placeholders, and `summary.verify` rejects sentences the facts do not support. Code writes every sentence about status, courts, flags and the years before the last three.
- **A failed or partial source is never shown as a clean result.** Reports, flags, summary and watches must all say what could not be checked.
- **Names of people** (representatives, parties in court cases) are shown to the user, but never logged, never sent to Claude and never put in code, tests, docs or commit messages. Use invented data such as `EXEMPLU SRL`.
- **Logs** contain the kind of an error (`logs.kind_of`), never its text, which can quote a user, a source or the bot token. What a user writes or searches for is not logged.
- Text from a source goes through `messages.safe` or `messages.code` before it reaches Telegram.
- Amounts are integers or `Decimal`, never floats.
- Stored data outlives code versions: `Report` JSON in `report_cache` and `watch.baseline` must still parse, so new model fields need defaults. `db.init_schema` upgrades existing databases, and it must check before altering, because `ALTER TABLE` and `CREATE INDEX` would wait for a running import.
- Court cases can only be searched by company name, so matches are uncertain and the texts say so.
- EU projects and the sanctions list are also matched by name. A project that may be another company's is counted as unclear, never attributed. A sanctions match means only the same name, and no match is never worded as "not sanctioned".
- ANAF can write a company's state into its name ("... SRL - ÎN INSOLVENȚĂ"). Use the helpers in `names.py` before comparing it with a stored name.
- People on the sanctions list and sole traders in the lists of EU projects are dropped at the import: never stored, never logged.
- An imported list that is cut off, much shorter than the last one, or lacks a quarter or programme imported before is refused, and the old data stays.

## Working mode

- **Larger features:** plan with `superpowers:writing-plans` and wait for the owner's approval. Then use `superpowers:subagent-driven-development`: a fresh implementer for each task, a separate reviewer after it, and a fix loop until the review is clean. Use the `feature-dev` agents to explore the code, and its code reviewers in the final review of the whole branch. If one of these plugins is missing, stop and ask for it to be installed.
- **Small changes**, such as wording, layout or a single bug, are made directly, without subagents.
- **Test-first.** Before a push, run the full test suite and ruff yourself rather than relying on a subagent's report.
- Plans in progress keep their briefs, reviews and a ledger of decisions in `.superpowers/sdd/<plan>/progress.md` (git-ignored). Read the ledger before resuming a plan.
- Use a separate git worktree for longer work, because the owner runs the bot from the main folder. The package is installed in editable mode from there, so in a worktree set `PYTHONPATH` to its `src` and link `.env`.
- Let the owner try visible changes in Telegram before they are pushed. Ask before pushing, deploying or anything that costs money beyond ordinary test checks.
- There is no GitHub Actions workflow, by decision. Tests run locally.
- Keep the README short: what a user needs, not technical detail.
