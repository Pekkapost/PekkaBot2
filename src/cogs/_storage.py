"""
Reading and writing the JSON files in `data/` that hold each cog's state.

Writes are atomic (write-tmp + rename), and a corrupted file is moved aside
so the bot can keep running. The leading underscore keeps this module from
being loaded as a cog.
"""

import json
import logging
import os
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

DATA_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "data")


def save_json(name: str, payload: object) -> None:
    """Write `data/<name>` via a .tmp file, so a crash can't leave a half-written one."""
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, name)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp_path, path)


def load_json(name: str) -> dict:
    """
    Read `data/<name>`. Missing file → empty dict. Corrupt file →
    quarantined to `<name>.bad-<timestamp>` and an empty dict.
    """
    path = os.path.join(DATA_DIR, name)
    if not os.path.exists(path):
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise json.JSONDecodeError("not an object", "", 0)
        return data
    except json.JSONDecodeError:
        bad_path = f"{path}.bad-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
        try:
            os.replace(path, bad_path)
            logger.error("Corrupted %s quarantined to %s; starting empty", name, bad_path)
        except OSError:
            logger.exception("Could not quarantine corrupted %s", path)
        return {}
