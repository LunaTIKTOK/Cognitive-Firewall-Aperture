"""Source-checkout compatibility alias for petit_lapin_cfa.policy_activation."""

import importlib
import sys

implementation = importlib.import_module('petit_lapin_cfa.policy_activation')
sys.modules[__name__] = implementation
