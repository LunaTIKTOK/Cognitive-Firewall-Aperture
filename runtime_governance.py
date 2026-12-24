"""Source-checkout compatibility alias for petit_lapin_cfa.runtime_governance."""

import importlib
import sys

implementation = importlib.import_module('petit_lapin_cfa.runtime_governance')
sys.modules[__name__] = implementation
