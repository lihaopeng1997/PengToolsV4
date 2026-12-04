from __future__ import annotations
import sys
from tools.agent_core import host_model_adapter as _shared

sys.modules[__name__] = _shared
