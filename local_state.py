"""Small JSON files shared by the popup and launcher."""
from contextlib import suppress
from datetime import datetime
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


LOG = None  # voice.log in the data folder, set at startup


def log(event, **details):
    """Keep timing and failure diagnostics here. Transcripts and service payloads are private."""
    if LOG:
        line = json.dumps({"time": datetime.now().isoformat(timespec="milliseconds"), "event": event, **details},
                          ensure_ascii=False)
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
