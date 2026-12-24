"""Source-checkout compatibility alias for petit_lapin_cfa.cfa_effect_reconciliation."""

import importlib
import sys

implementation = importlib.import_module('petit_lapin_cfa.cfa_effect_reconciliation')
sys.modules[__name__] = implementation
