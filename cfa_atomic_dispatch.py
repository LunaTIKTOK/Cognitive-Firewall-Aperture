"""Source-checkout compatibility alias for petit_lapin_cfa.cfa_atomic_dispatch."""

import importlib
import sys

implementation = importlib.import_module('petit_lapin_cfa.cfa_atomic_dispatch')
sys.modules[__name__] = implementation
