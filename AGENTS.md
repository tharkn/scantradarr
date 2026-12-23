# Scantradarr: rules for AI agents

Read `README.md` first, then the wiki: what the app does, its settings, how to run it. The wiki is its own git repository,
`scantradarr.wiki`, cloned next to this one. This project is written by AI agents from the
owner's requests, so this file is the memory between sessions. Update it when a rule changes.

## Commands

    .venv/bin/python -m pytest tests -q          # a few seconds, no Claude call, no model needed
    .venv/bin/python translate.py FILE.cbz -o OUT --lang fr --series "Name"     # real translation: uses the owner's plan

The wiki's Installation page shows how to run the web app locally. After any change, check the **whole app**, not only the screens you
changed: styles and scripts are shared, so a new class name can break another page. Run `python tests/screens.py URL FOLDER`
(its first lines say how), look at every picture at desktop and phone width (390 px), and compare them with the last release:
screens you did not change must be identical. No error in the console, no sideways scrolling.

## How it fits together

- `web.py` runs `translate.py` as a separate process, one file at a time. It reads progress from lines starting with
  `@@` followed by JSON; exit code 75 means the Claude plan limit is reached.
- The queue lives in the web process: one uvicorn worker only.
- Data folder: `config.yaml`, `models/`, `covers/`, `session_key`, and `scantradarr.db` unless PostgreSQL is configured.
- Database (`db.py`): queue, glossaries, and per file the reading (`pages`, shared by all languages) and the translation
  (`lines`, one set per language). `web.py` and `translate.py` both open it, so a change is one `DB.writing()` block.
  The web app picks the database when it starts or when Settings changes it, and hands it to `translate.py`.
- Translations go to `<translated folder>_<language code>/<series>/<same file name>`, e.g. `mangas_translated_fr/Hell Mode/`.
  `language_folder()` is the only place that builds it. The app creates missing folders.
- The language of a series is its own choice if it has one, otherwise the one in Settings. `language_of()` is the only
  place that decides it.

- While the server is away, `api()` in `app.js` waits and repeats reads, never writes. Every answer carries `X-Version`: an open
  page reloads itself when it changes, unless something is being written.
- The schedule lives in `Queue.next()`: it adds one file at a time, marked `automatic`, when nothing else waits. It must never
  spend more of the Claude plan than `files` a day, also after a restart (`state` table, key `automatic`).
- To check: the `checks` table holds what `translate.py` found (`flag()`) and what the user accepted. `problems()` in `web.py` is the
  only place that decides what still counts; glossary differences are computed there, never stored unless accepted.
- "Translate again" in Review is the one request to Claude made by the web process itself (`T.retranslate()`). It saves
  nothing: only the user's save does.
- Metrics (`metrics.py`): on their own port, without login, so never a name of a series or a file in them. `translate.py` sends
  counters with `metrics.report()`. A new metric goes in `HELP`, in `prepare()` if it is a counter, and in the wiki's Metrics page.

## Rules

- Never write to the library. Never overwrite or delete a translated file without an explicit action of the user.
- A file already in the target language is hardlinked, not translated.
- Don't add a language unless the owner asks. Never write "French" in the code or the screens: take the name, the forms
  of address and the code from `languages.py`.
- Changing a table needs a higher `VERSION` in `db.py` and a conversion of what exists in `upgrade()`: translations
  cost the owner plan usage.
- SQL must run on SQLite and PostgreSQL: `?` placeholders, `ON CONFLICT`, no feature of only one. Run the tests on both.
- Every path and series name that comes from the browser is checked to stay inside its folder.
- A setting of the Settings screen lives in `config.yaml`: add it to `config.py` (list and commented template), and write it
  only through `save_settings()`, which keeps comments and edits made by hand. The only secret allowed there is the
  PostgreSQL password, which the API never returns; `SCANTRADARR_POSTGRES_PASSWORD` wins over it and locks it.
- Every route needs a session except those in `OPEN`. The page policy is `default-src 'self'`: no inline script or
  style, nothing loaded from another site.
- No build step and no JavaScript framework. Add a dependency only when there is no reasonable way without it.
- Models are public files on the bucket `scantradarr`, downloaded without a key. A new or changed one is uploaded
  there first, then its checksum goes in `model_files.py`. Nothing private ever goes on that bucket.
- Versions are pinned. `onnxruntime-gpu` stays at 1.26.0: later versions need an NVIDIA driver 580 or newer.
- Texts of the app: plain English, short, saying what to do next. Same for comments, and only where the code can't say it.
- New behaviour comes with a test. Tests never call Claude or the network.

## Git

- Never commit models, manga pages or text, glossaries, or secrets (`.gitignore` covers the usual places).
- No `Co-Authored-By` or other attribution lines in commits.
- A change in what the user sees, a setting or a variable updates its wiki page. `README.md` stays a short overview.
- Commit or push only when the owner asks. A push to `main` publishes a new `latest` image.
- A release is `vX.Y.Z` on a commit of `main` that has `RELEASE = "X.Y.Z"` in `web.py`; `release.yml` tags its image with the same name. Its notes give that tag,
  never `latest`.
