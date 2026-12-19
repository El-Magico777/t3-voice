"""Small JSON files shared by the popup and launcher."""
from contextlib import suppress
from datetime import datetime
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


LOG = None  # voice.log in the data folder, set at startup


class VoiceError(RuntimeError):
    """A message written by this app that is safe to show in the popup."""


def log(event, *, reason=None, chars=None, where=None):
    """Accept only technical fields. No error messages, transcripts, identifiers or attachments."""
    if LOG:
        details = {k: v for k, v in (("reason", reason), ("chars", chars), ("where", where)) if v is not None}
        line = json.dumps({"time": datetime.now().isoformat(timespec="milliseconds"), "event": event, **details})
        with suppress(OSError), LOG.open("a", encoding="utf-8") as file:
            file.write(line + "\n")


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def write_json(path, data):
    """Replace a complete file so an interrupted write leaves the previous value intact."""
    update = NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    temp = Path(update.name)
    try:
        with update:
            json.dump(data, update)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
