"""Source-checkout compatibility alias for petit_lapin_cfa.policy_snapshot."""

import importlib
import sys

implementation = importlib.import_module('petit_lapin_cfa.policy_snapshot')
sys.modules[__name__] = implementation
