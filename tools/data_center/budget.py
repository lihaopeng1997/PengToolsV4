from __future__ import annotations
import sys
from tools.agent_core import budget as _shared

sys.modules[__name__] = _shared
