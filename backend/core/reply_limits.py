"""Chat and subtask budgets; the browser imports the same JSON at build time."""

import json
from importlib.resources import files

_limits = json.loads(files(__package__).joinpath("reply_limits.json").read_text(encoding="utf-8"))
LONG_REPLY_REPORT_CHARS: int = _limits["LONG_REPLY_REPORT_CHARS"]
REPORT_PREVIEW_CHARS: int = _limits["REPORT_PREVIEW_CHARS"]
QUOTE_EXCERPT_MAX_CHARS: int = _limits["QUOTE_EXCERPT_MAX_CHARS"]
