"""splash-proxy: supervisor and OpenAI-compatible gateway for Splash instances."""

import json as _json
import os as _os

_VERSION_FILE = _os.path.join(
    _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))), "package.json")
try:
    with open(_VERSION_FILE, encoding="utf-8") as _version_file:
        __version__ = str(_json.load(_version_file).get("version") or "0.0.0")
except (OSError, ValueError, AttributeError):
    __version__ = "0.0.0"
