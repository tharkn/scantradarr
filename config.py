"""config.yaml: the settings of the app, edited by hand or from the Settings screen.

The app reads it when it starts. What is changed in the browser is written back at once, only the lines that changed:
comments, and edits made by hand in the meantime, are kept."""

import io
import os

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
from ruamel.yaml.scalarstring import DoubleQuotedScalarString

TEXTS = ("library", "translated", "language", "models_url")
POSTGRES = {"host": None, "port": 5432, "database": "scantradarr", "user": "scantradarr", "password": None}
TEMPLATE = """\
# Settings of Scantradarr. They can also be changed in the app, which then updates this file.
# After editing it by hand, restart the app.

# Where your manga are, with one folder per series. The app never changes these files.
library:

# Where the translated files go. The app adds the language code, then one folder per series, and creates what is missing:
# /media/mangas_translated gives /media/mangas_translated_fr/Hell Mode
translated:

# Language to translate into. Only fr is supported for now.
language:

# Where the models are downloaded from.
models_url:

# Database. Without this section, the app keeps everything in a SQLite file, scantradarr.db, next to this one.
# To use PostgreSQL, create an empty database and its user, remove the # below and restart the app: it makes its tables
# and, the first time, copies what the SQLite file holds. This can also be done in the app, under Settings.
# When the environment variable SCANTRADARR_POSTGRES_PASSWORD is set, it is used instead of the password here.
# postgres:
#   host: postgres.example.com
#   port: 5432
#   database: scantradarr
#   user: scantradarr
#   password: "secret"

# Series with their own language:
# series:
#   Hell Mode:
#     language: fr
"""


class ConfigError(Exception):
    pass


def yaml():
    tool = YAML()  # keeps comments and order
    tool.preserve_quotes = True
    tool.width = 4096
    return tool


def read(path):
    """The document as it is in the file, checked. Empty if there is no file."""
    try:
        data = yaml().load(path.read_text())
    except FileNotFoundError:
        data = None
    except (YAMLError, UnicodeDecodeError) as error:
        mark = getattr(error, "problem_mark", None)
        raise ConfigError(f"{path} is not valid YAML{f', line {mark.line + 1}' if mark else ''}. "
                          "Text that contains { } or : needs quotes.") from error
    except OSError as error:
        raise ConfigError(f"{path} can't be read ({error.strerror}).") from error
    data = yaml().load("{}") if data is None else data
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: write one setting per line, as in language: fr")
    for key, value in data.items():
        if key == "series":
            if value is not None and not (isinstance(value, dict) and all(
                    v is None or isinstance(v, dict) and set(v) <= {"language"} and isinstance(v.get("language", ""), str)
                    for v in value.values())):
                raise ConfigError(f"{path}: under series, write the name of each series, then its language below it.")
        elif key == "postgres":
            check_postgres(path, value)
        elif key not in TEXTS:
            raise ConfigError(f"{path}: unknown setting {key}. Settings: {', '.join(TEXTS)}, postgres, series.")
        elif value is not None and not isinstance(value, str):
            raise ConfigError(f"{path}: {key} must be text. Put it between quotes.")
    return data


def check_postgres(path, value):
    if not isinstance(value, dict) or not value.get("host"):
        raise ConfigError(f"{path}: postgres needs at least a host. Without PostgreSQL, remove the whole section.")
    for key, setting in value.items():
        if key not in POSTGRES:
            raise ConfigError(f"{path}: unknown setting {key} under postgres. Settings: {', '.join(POSTGRES)}.")
        if setting is not None and (not isinstance(setting, int) or isinstance(setting, bool) if key == "port"
                                    else not isinstance(setting, str)):
            raise ConfigError(f"{path}: {key} under postgres must be "
                              + ("a number, without quotes." if key == "port" else "text. Put it between quotes."))


def postgres(path):
    """How to reach PostgreSQL, or None to use SQLite."""
    section = read(path).get("postgres")
    return section and {**POSTGRES, **{key: value for key, value in section.items() if value is not None}}


def set_postgres(path, server):
    """Write the postgres section, or remove it when server is None. Only the keys given in server are touched."""
    data = read(path)
    if server is None:
        data.pop("postgres", None)
    else:
        if data.get("postgres") is None:
            data["postgres"] = yaml().load("host: x")  # a block, not { }
        section = data["postgres"]
        for key in server:
            if server[key] is None:
                section.pop(key, None)
            elif section.get(key) != server[key]:
                section[key] = server[key] if key == "port" else DoubleQuotedScalarString(server[key])
    write(path, data)


def load(path):
    """{setting: value} for what is set, and {series: language}."""
    data = read(path)
    series = {str(name): v["language"] for name, v in (data.get("series") or {}).items() if v and v.get("language")}
    return {key: str(data[key]) for key in TEXTS if data.get(key)}, series


def write(path, data):
    text = io.StringIO()
    yaml().dump(data, text)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    if (data.get("postgres") or {}).get("password"):
        mode = 0o600
    try:
        partial.touch(0o600)
        partial.write_text(text.getvalue())
        partial.chmod(mode)
        partial.replace(path)
    except OSError:  # a file mounted alone in a container can't be replaced, only written
        partial.unlink(missing_ok=True)
        path.write_text(text.getvalue())


def create(path, values, series):
    data = yaml().load(TEMPLATE)
    for key, value in values.items():
        data[key] = DoubleQuotedScalarString(value)
    write(path, data)
    update(path, {}, {}, {}, series)


def check_writable(path):
    """Before changing anything: the file must be valid and the app must be able to write it."""
    read(path)
    if path.exists() and not os.access(path, os.W_OK):
        raise ConfigError(f"{path} is read-only: change the settings in that file and restart the app.")


def update(path, old, new, old_series, new_series):
    """Write what differs between old and new, and nothing else."""
    if old == new and old_series == new_series:
        return
    data = read(path)
    for key, value in new.items():
        if old.get(key) != value:
            data[key] = DoubleQuotedScalarString(value)
    for name in old_series.keys() | new_series.keys():
        language = new_series.get(name)
        if old_series.get(name) == language:
            continue
        if data.get("series") is None:
            data["series"] = yaml().load("a: 1")  # a block, not { }
            del data["series"]["a"]
        series = data["series"]
        key = next((k for k in series if str(k) == name), name)
        if language:
            entry = yaml().load("language: x")
            entry["language"] = language
            series[key] = entry
        else:
            series.pop(key, None)
            if not series:
                del data["series"]
    write(path, data)
