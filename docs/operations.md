# Operations: running the study

How the study app was deployed and run, and how its data was collected, checked and scored. None
of this is needed to read the paper, run the app locally or reproduce the paper's numbers: for
those, see the [README](../README.md). This is for anyone deploying the study again, or checking
how the data was handled.

## Deployment

The study ran on Vercel, with participant data in Neon Postgres. The app's filesystem on Vercel
is ephemeral, so event logs **must** go to the database — a file sink there silently loses the
study data. To deploy it again:

```bash
vercel login
vercel link

# Provision Neon. This injects DATABASE_URL into the Vercel project automatically.
vercel integration add neon

# Bring the connection string down locally (gitignored).
vercel env pull .env.local

# Create the tables, then prove the whole path works before any participant uses it.
uv run python scripts/init_db.py
uv run python scripts/verify_deployment.py

vercel deploy            # preview URL
vercel deploy --prod     # once the preview checks out
```

`verify_deployment.py` writes a complete synthetic session, reads it back, checks every field
survived including nested JSONB answers and null browser timings, confirms the database refuses a
second answer for the same task and ignores a replayed event, then deletes exactly what it wrote.
It passed against a local Postgres 16 on 2026-09-16, and again for schema v6 on 2026-09-21. On
2026-09-22 it passed against the production Neon database, after `init_db.py` had upgraded that
database from v5 in place. The test suite executes no SQL at all, so re-run the script after any
schema change.

`init_db.py` also checks that every column the logger writes exists on the table. `CREATE TABLE IF
NOT EXISTS` does nothing to a table created under an older schema, so a missed migration would
otherwise drop a column's worth of data silently.

Use Neon's **pooled** connection string. Serverless functions churn connections; the direct endpoint
runs out.

`pyproject.toml` pins Vercel's entrypoint to `src.app:server`, the Flask instance inside the Dash
app, and keeps pandas, pyarrow and scipy in the `dev` group so they never ship.
`scripts/check_bundle.py` (in the README's Checks) proves the app runs without them.

### Secrets

This repo is public. `DATABASE_URL` belongs in Vercel's environment variables and in `.env.local`
only; `.env` and `.env.*` are gitignored. See [.env.example](../.env.example).

## When the database is unreachable

A participant's session does not stop. Event writes retry connection failures within an 8-second
budget, then spool: into the participant's browser session storage, replayed automatically on their
next click once the database answers, and into a JSONL file. After one failure the app skips the
database for 20 seconds, so an outage costs one wait, not one per click. A `sink_recovered` event
marks every session that went through this.

Measured against a genuinely unreachable Postgres: the first write of an outage took ~10 s (two 5 s
connect timeouts), later ones ~0 s. Once the 20-second pause lapses, the next interaction waits one
5 s connect timeout **inside the task's measured time**, in the interactive condition only. That is
why `docs/study-design.md` §7 reports degraded sessions and re-runs timing analyses without them.
No study session was degraded.

Participant assignment cannot be spooled — inventing one would break the counterbalancing — so if
the database is down when someone enters their ID, they see "We could not start your session" and
can press Continue again.

The file copy of the spool is recoverable only where the filesystem persists:

```bash
uv run python scripts/recover_spool.py           # dry run: what is spooled
uv run python scripts/recover_spool.py --apply   # replay into Postgres, idempotent
```

On Vercel it lives in `/tmp`, which is per-instance and cannot be read back out of a running
function; there, the browser copy is the one that counts. Write-ups should say *the session
continues and the loss is recorded*, not that no data can be lost.

## Getting the data back out

```bash
uv run python scripts/export_logs.py                 # everything, to CSV
uv run python scripts/export_logs.py --participant P07
```

Reads from Postgres when `DATABASE_URL` is set and from local JSONL sessions otherwise.

## Viewing collected data

```bash
uv run python scripts/view_data.py                          # local JSONL sessions
uv run --env-file .env.local python scripts/view_data.py    # Neon
uv run python scripts/view_data.py --events data/study_logs/events.csv
```

Opens a local dashboard at http://127.0.0.1:8051. It has four tabs:

- **Health:** collection checks (manipulation check, consent, duplicate answers, unfinished
  sessions, outages, schema version, answer key) and the 2×2 cell balance.
- **Participants:** progress, Paas and accuracy per condition. Select a row to see each answer and
  the session's event timeline.
- **Events:** every raw event, with filtering.
- **Summary:** the §7 report, plus CSV downloads in the `export_logs.py` / `score_study.py`
  formats.

It is read-only and serves on localhost only. It never deploys, because it lives in `analysis/`
with the answer key. Justifications are hidden unless you tick the box, since reading them beside
their condition breaks the blind coding in §7. The downloads always include them. Data loads when
the page opens and again when you press Reload; the page doesn't poll, so it won't keep Neon
awake.

## Scoring

Offline, against the pre-registration in `docs/study-design.md` §7. Everything below writes under
`data/study_logs/`, which is gitignored: it is participant data, including free text. The order
the steps ran in is in the README's "Reproducing the paper".

```bash
uv run python scripts/score_study.py                        # accuracy, Paas, timing, exclusions
uv run python scripts/score_study.py --events data/study_logs/events.csv

uv run python scripts/code_justifications.py sheets         # the blind RQ2 sheet
uv run python scripts/code_justifications.py depth          # depth and each code, with and without T1

uv run python scripts/code_justifications.py rubric-sheets  # T1's descriptions, the blind sheet
uv run python scripts/code_justifications.py rubric         # T1 verdicts and parts scores
```

One grader codes everything (2026-11-11; `SINGLE_GRADER` in `analysis/coding.py`), by
[grading-rules.md](grading-rules.md), reviewing every code of a draft by Claude, which is kept
beside each sheet as `*_draft.csv`. With it set to None, the pre-registered two-coder procedure
runs instead: second sheets, `kappa`, and settling T1's disagreements.

Run the rubric steps before `score_study.py`'s final run: a participant's T1–T6 accuracy is not
computed while their T1 is uncoded.

The answer key is in `analysis/keys.py`, **derived from the data** by each item's stated rule and
checked against §4; `score_study.py` refuses to run if they disagree. `analysis/` is excluded from
the Vercel bundle and never imported by the app, so the key does not ship. The coding sheets carry
only an opaque id and the text, shuffled with a recorded seed; `key.csv`, which unblinds them, is for
the analyst and must not go to a coder.

Analysis refuses to pool records logged under different schema versions, except v22 and v23, which
`analysis/reshape.py` declares poolable (`docs/study-design.md` §10).

The public release in `data/release/` is built from these outputs by `scripts/export_release.py`
(`review`, then `build`, then `check`). Free text is held back until its review decision is made,
and `tests/test_release.py` checks the result.

## How the study was run

Sessions were run in person, with the researcher script in `docs/study-design.md` §8. Each
participant was assigned their counterbalancing cell from the database sequence. The first study
participant was seq 14 (interactive first, form A); seq 13 and below were tests and the pilot.

```bash
# During collection: cell balance, unfinished sessions, outages, the manipulation check (Health tab)
uv run --env-file .env.local python scripts/view_data.py

# After each session: signed consent forms -> encrypted 7-Zip on the Drive, then out of Neon
uv run --env-file .env.local python scripts/archive_consents.py

# A withdrawal request, within two weeks of a session: dry run first, then --apply
uv run --env-file .env.local python scripts/withdraw_participant.py P07
uv run --env-file .env.local python scripts/withdraw_participant.py P07 --apply
```

Without `--env-file .env.local`, `withdraw_participant.py` touches local files only and leaves the
participant's data in Neon. The last withdrawal window closed on 2026-11-24, two weeks after the
last session.

One pilot session was run on 2026-10-12. Its data is kept out of the study, and the changes it led
to are listed in `docs/study-design.md` §10. There was no second pilot, so the pilot checks in §10
were read from the study's own data after collection (`analysis/report.py`).
