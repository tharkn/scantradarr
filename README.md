# Scantradarr

A self-hosted web app that translates English manga (CBZ files) and redraws the pages, in the style of the *arr apps.
Only French is supported for now.

> **This project is fully AI-driven.** The code, the tests and the documentation are written by an AI (Claude Code)
> from the owner's requests, and the translations are made by Claude. Nobody has reviewed the code line by line:
> keep that in mind before you expose it or rely on it.

## What it does

- Shows your library as series, volumes and chapters, and translates what you pick, or on a daily schedule.
- Hardlinks files that are already in French, and never changes the library.
- Keeps a glossary per series: names, terms, tu or vous, style notes.
- Lists the lines that need a look, and lets you correct, resize, turn or retranslate each one.

It runs as a container, ideally with an NVIDIA card, and uses your Claude plan through Claude Code. The text of the
pages, and crops of the unclear parts, are sent to Anthropic; everything else stays on your machine.

## Documentation

It is in the [wiki](https://github.com/tharkn/scantradarr/wiki):

- [Installation](https://github.com/tharkn/scantradarr/wiki/Installation)
- [Translating](https://github.com/tharkn/scantradarr/wiki/Translating) and [Review and corrections](https://github.com/tharkn/scantradarr/wiki/Review-and-corrections)
- [Configuration](https://github.com/tharkn/scantradarr/wiki/Configuration), [Sign-in](https://github.com/tharkn/scantradarr/wiki/Sign-in), [Database](https://github.com/tharkn/scantradarr/wiki/Database), [Metrics](https://github.com/tharkn/scantradarr/wiki/Metrics)
- [How it works](https://github.com/tharkn/scantradarr/wiki/How-it-works) and [Development](https://github.com/tharkn/scantradarr/wiki/Development)

## Licence

The code of this project is under the MIT licence (`LICENSE`). What it uses keeps its own:

Detector and LaMa models: Apache 2.0 ([ogkalu](https://huggingface.co/ogkalu)). Text mask model: from
[manga-image-translator](https://github.com/zyddnys/manga-image-translator), GPL-3.0. Text reader: RapidOCR, Apache 2.0.
Fonts: Comic Neue, Bangers and Roboto Condensed, Open Font License (`fonts/`).
