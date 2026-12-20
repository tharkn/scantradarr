# Scantradarr

A self-hosted web app that translates English manga (CBZ files) and redraws the pages, in the style of the *arr apps.
Only French is supported for now; `languages.py` says how to add a language.

> **This project is fully AI-driven.** The code, the tests and this documentation are written by an AI (Claude Code)
> from the owner's requests, and the translations are made by Claude. Nobody has reviewed the code line by line:
> keep that in mind before you expose it or rely on it.

## What it does

- Shows the library as series, volumes and chapters, and translates what you pick, one file at a time.
- Hardlinks files that are already in the right language instead of translating them.
- Keeps one glossary per series and language (names, terms, tu or vous, style notes) and adds to it as it translates.
- Shows original and translated pages side by side, to correct a line and redraw the page. The left and right arrow keys turn the pages.
- Never changes the files of the library.

## How a file is translated

1. A detector finds the speech bubbles and the text.
2. The text is read by Apple Vision on a Mac, or RapidOCR on Linux. Claude reads what is unclear.
3. Claude translates the chapter, following the glossary.
4. The English is erased (plain fill, or LaMa over drawings) and the translation is lettered in its place.

Each step is kept in the database, so a stopped translation picks up where it was. Claude runs through Claude Code
and uses the limits of your Claude plan. The text of the pages, and crops of the unclear parts, are sent to Anthropic;
everything else stays on your machine.

## Files

| | |
| --- | --- |
| `translate.py` | does the work; also usable alone, see `python translate.py --help` |
| `web.py`, `static/` | the web app around it (FastAPI, plain HTML, CSS and JavaScript) |
| `languages.py` | the languages |
| `db.py` | the database: SQLite or PostgreSQL |
| `config.py` | reads and writes `config.yaml` |
| `metrics.py` | metrics for Prometheus |
| `model_files.py` | the models: names, checksums, download |
| `AGENTS.md` | rules for AI agents that edit this project |

## Run it on a Mac

Needs Python 3.13 and [Claude Code](https://claude.com/claude-code), signed in.

    python3.13 -m venv .venv
    .venv/bin/pip install -r requirements-dev.txt
    SCANTRADARR_NO_LOGIN=1 SCANTRADARR_LIBRARY=<english> SCANTRADARR_OUT=<translated> SCANTRADARR_DATA=<data> \
      .venv/bin/uvicorn web:app --host 127.0.0.1 --port 8765

`SCANTRADARR_NO_LOGIN=1` turns the sign-on off: never use it on an address others can reach.

## Image

On every push to `main`, GitHub Actions runs the tests, then builds `ghcr.io/tharkn/scantradarr` (amd64) with
two tags: `latest`, and `sha-<commit>`. Publishing a GitHub release, named like `v1.2.3`, gives the image of its commit
that version as a third tag. Run a version, not `latest`: it never changes, and going back is choosing the one before. It uses an NVIDIA card through the `nvidia`
container runtime (driver 525 or newer), and the processor when there is none.

## Automatic translation

Off by default. Turned on in Settings, it translates by itself every day between two times, up to a number of files a day, and
takes one file of each series in turn. You choose the series on their pages, or take all of them and turn some off.

- What you add to the queue yourself goes first, and doesn't count. Nor do files already in the right language.
- Every other file uses your Claude plan. At its limit, the queue waits and tries again until the end time.
- After the end time no new file starts, but the current one is finished.
- A file that failed is not tried again until you ask. One you stop is left alone until the next day.
- Files that changed in the last 10 minutes wait: they may still be being copied.

The times are those of the server: in a container, set `TZ`, for example `TZ=Europe/Paris`.

## To check

This page lists what needs your eyes, with a count in the menu:

- lines too long for their space, shown with a picture of the result;
- lines that Claude left out, still in English;
- lines that don't use the word of the glossary. Many are fine: "ten days" is not the power called Ten;
- files that failed, and a queue stopped by an error.

**Correct** opens the line in Review. There, every line has two more choices, applied when you save: **Smaller lettering**, a fifth smaller, or for a line
that was too long, as small as it needs, down to 8 px instead of 13; and **Text direction**, to letter it vertically like
text that was vertical in the original. **It's fine** takes it off the list, until its text or its glossary term changes.

In Review, any line can be asked again: open **Translate again**, write a note if you like ("Ten is the number
here") and choose **Ask Claude**. It is open already on lines that differ from the glossary. Claude's answer fills the text, and is only used when you save. It uses your plan.

## Glossaries

One per series folder and per language, edited on the series page.
On the command line, name it with `--series "Hell Mode"`.

## Settings

In `config.yaml`, in the data folder. The app creates it at the first start, and its Settings screen edits the same file:

```yaml
library: "/media/Mangas"
translated: "/media/mangas_translated"   # gives /media/mangas_translated_fr/Hell Mode
language: "fr"
models_url: "https://scantradarr.s3.fr-par.scw.cloud"
automatic:
  enabled: true
  from: "01:00"
  until: "07:00"
  files: 10                         # a day, at most
  series: chosen                    # or all
series:                             # only those with their own choices
  Hell Mode:
    language: fr
    automatic: true
```

A change made in the app is written at once and keeps your comments. After editing the file by hand, restart the app.
The app adds the language code and the series to `translated`, and creates the folders that are missing. Files already
translated don't follow when you change it: move them yourself.

Logins, keys and the places of things are environment variables:

| Variable | Meaning |
| --- | --- |
| `SCANTRADARR_LIBRARY`, `SCANTRADARR_OUT`, `SCANTRADARR_DATA` | English files (read only), translated files, and what the app keeps: `config.yaml`, models, SQLite database. `/media/mangas`, `/media/mangas_translated`, `/data` in the container |
| `SCANTRADARR_POSTGRES_PASSWORD` | used instead of the PostgreSQL password in `config.yaml`, and locks it in Settings |
| `SCANTRADARR_CONFIG` | another place for `config.yaml` |
| `SCANTRADARR_MODELS_URL` | first value of the models address; default: the public bucket of the project |
| `SCANTRADARR_LANGUAGE` | first value of the language in Settings; default `fr`, the only one for now |
| `OIDC_ISSUER` | address of your OIDC provider, e.g. `https://sso.example.com` |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | from your OIDC provider |
| `PUBLIC_URL` | address of the app, e.g. `https://scantradarr.example.com` |
| `OIDC_GROUP` | only this group may sign in, e.g. `admins`; leave out for everyone with an account |
| `SCANTRADARR_METRICS_PORT` | optional: serves metrics on this port, see Metrics |
| `CLAUDE_CODE_OAUTH_TOKEN` | from `claude setup-token` |
| `CLAUDE_MODEL` | default `sonnet` |

`SCANTRADARR_LIBRARY`, `SCANTRADARR_OUT`, `SCANTRADARR_LANGUAGE` and `SCANTRADARR_MODELS_URL` only count
for what `config.yaml` doesn't say, so in practice for the first start. In the container, only mounted folders can be chosen.

The library and the translated folder must be on the same disk and reached through **one** mounted folder
(for example `/srv/media` as `/media`, with `SCANTRADARR_LIBRARY=/media/Mangas` and `SCANTRADARR_OUT=/media/mangas_translated`):
files already in the right language are hardlinked, and that fails between two separate mounts.

Without the sign-on settings the app refuses to start. `/healthz` is open, for health checks.
Sessions last 12 hours; deleting `session_key` in the data folder signs everyone out.

## Database

The queue, the glossaries and the translations are in a database. There is nothing to set up: by default it is a SQLite
file, `scantradarr.db` in the data folder.

To use PostgreSQL (tested with 16), create an empty database and its user, then fill in Database in the Settings screen. The
app tests the connection before it switches. Or add this to `config.yaml` and restart the app:

```yaml
postgres:
  host: postgres.example.com
  port: 5432                # these three can be left out when they are as here
  database: scantradarr
  user: scantradarr
  password: "secret"
```

When the environment variable `SCANTRADARR_POSTGRES_PASSWORD` is set, it is used instead of that password, which can then
not be changed in the app.

The app makes its tables. The first time, it copies what the SQLite file holds, then no longer uses that file. Going back
to SQLite does not copy anything back. If PostgreSQL can't be reached when the app starts, it stops and says why: it never
falls back to SQLite, which would show old data.

To back up the app, copy the data folder while the app is stopped, plus the PostgreSQL database if you use one.

## Models

They are not in the image. The app downloads them into `models/` of the data folder the first time it needs them (about
320 MB), from public files that need no account, and refuses any file whose checksum is not the one in `model_files.py`.

## Metrics

With `SCANTRADARR_METRICS_PORT=9100`, for example, the app answers Prometheus at `/metrics` on that port. It is off by default
and has no login: let only your monitoring reach it. The app's own port never shows metrics. All names start with `scantradarr_`:

| Metric | Meaning |
| --- | --- |
| `library_files`, `library_translated_files` | files in the library, and those with a translation, per language (counted every 5 minutes) |
| `queue_files`, `queue_paused`, `running_seconds` | files waiting, running and failed; paused by the Claude plan limit or by an error; age of the current file |
| `files_total`, `pages_total` | files finished (`translated`, `linked`, `failed`) and pages translated |
| `stage_seconds_total` | time spent in each stage: `download`, `read`, `translate`, `letter` |
| `claude_requests_total`, `claude_tokens_total` | requests to Claude by result, and tokens by kind |
| `model_loads_total` | models loaded on the `graphics_card` or the `cpu` |
| `database_up`, `process_start_time_seconds` | whether the database answers, and when the app started |

Names of series and files are never in the metrics.

## Login

The app supports OIDC login, with PKCE. At your provider, set the redirect address to `<PUBLIC_URL>/auth/callback` and allow
the scopes `openid`, `profile` and `groups`.

## Tests

    .venv/bin/python -m pytest tests -q

On SQLite by default. On PostgreSQL, with a database kept for this (its tables are deleted):

    TEST_POSTGRES="host port database user password" .venv/bin/python -m pytest tests -q

## Licence

The code of this project is under the MIT licence (`LICENSE`). What it uses keeps its own:

Detector and LaMa models: Apache 2.0 ([ogkalu](https://huggingface.co/ogkalu)). Text mask model: from
[manga-image-translator](https://github.com/zyddnys/manga-image-translator), GPL-3.0. Text reader: RapidOCR, Apache 2.0.
Fonts: Comic Neue and Bangers, Open Font License (`fonts/`).
