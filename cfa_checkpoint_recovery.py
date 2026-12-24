"""Source-checkout compatibility alias for petit_lapin_cfa.cfa_checkpoint_recovery."""

import importlib
import sys

implementation = importlib.import_module('petit_lapin_cfa.cfa_checkpoint_recovery')
sys.modules[__name__] = implementation
