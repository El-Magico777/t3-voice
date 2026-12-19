"""Small JSON files shared by the popup and launcher."""
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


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
