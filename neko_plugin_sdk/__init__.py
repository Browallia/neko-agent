"""The public in-process Neko plugin SDK (also available at its legacy import path)."""

import sys

from backend.plugins import sdk as _sdk

sys.modules[__name__] = _sdk
