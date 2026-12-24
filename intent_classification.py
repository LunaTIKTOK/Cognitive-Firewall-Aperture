"""Source-checkout compatibility alias for petit_lapin_cfa.intent_classification."""

import importlib
import sys

implementation = importlib.import_module('petit_lapin_cfa.intent_classification')
sys.modules[__name__] = implementation
