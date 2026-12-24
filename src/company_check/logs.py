"""What the log looks like, and what must never be in it: a token, or the text of an error.

The text of an error can quote a user, a source or a secret, so only its kind and its place are logged.
"""

import json
import logging
import re
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

type LogFormat = Literal["text", "json"]

_PACKAGE = Path(__file__).parent
# A Telegram token, as in the address of every request to Telegram.
_TOKEN = re.compile(r"\d+(?::|%3A)[\w-]{30,}", re.IGNORECASE)
# What the libraries log from. The clients report every request, with its address, and Anthropic's whole requests.
_LEVELS = {"httpx": logging.WARNING, "httpx2": logging.WARNING, "anthropic": logging.INFO}


def kind_of(error: BaseException) -> str:
    """The kind of an error and where it was raised, in this package if possible."""
    places = [(Path(frame.f_code.co_filename), line) for frame, line in traceback.walk_tb(error.__traceback__)]
    places = [place for place in places if _PACKAGE in place[0].parents] or places
    name = type(error).__name__
    return f"{name} at {places[-1][0].name}:{places[-1][1]}" if places else name


def _without_errors(value: object) -> object:
    return kind_of(value) if isinstance(value, BaseException) else value


def _message(record: logging.LogRecord) -> str:
    message = str(_without_errors(record.msg))
    if record.args:
        args = record.args
        try:
            message %= tuple(map(_without_errors, args)) if isinstance(args, tuple) else args
        except (TypeError, ValueError):
            # The arguments do not fit. The template alone says enough.
            pass
    error = record.exc_info[1] if record.exc_info else None
    if not record.name.startswith("company_check"):
        # What follows the first line describes objects, with the errors in them.
        message = message.partition("\n")[0]
        if error and str(error):
            message = message.replace(str(error), type(error).__name__)
    if error:
        message = f"{message}: {kind_of(error)}"
    return _TOKEN.sub("***", message)


class _Text(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return f"{self.formatTime(record)} {record.levelname} {record.name}: {_message(record)}"


class _Json(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        time = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
        return json.dumps({"time": time, "level": record.levelname, "module": record.name, "message": _message(record)})


def configure(log_format: LogFormat, level: int) -> None:
    """Send everything that is logged, also by libraries, to standard error in this format."""
    root = logging.getLogger()
    # A library may have added one of its own.
    for handler in [handler for handler in root.handlers if type(handler) is logging.StreamHandler]:
        root.removeHandler(handler)
    handler = logging.StreamHandler()
    handler.setFormatter(_Json() if log_format == "json" else _Text())
    root.addHandler(handler)
    root.setLevel(level)
    for name, least in _LEVELS.items():
        logging.getLogger(name).setLevel(least)
