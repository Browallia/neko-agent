"""The public in-process Neko plugin SDK (also available at its legacy import path)."""

import sys
from typing import TYPE_CHECKING

from backend.plugins import sdk as _sdk

if TYPE_CHECKING:
    from backend.plugins.sdk import *  # noqa: F403 - static view of the public __all__
    from backend.plugins.sdk import __all__ as __all__

sys.modules[__name__] = _sdk
