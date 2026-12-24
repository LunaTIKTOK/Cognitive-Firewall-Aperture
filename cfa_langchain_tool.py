"""Source-checkout compatibility alias for petit_lapin_cfa.cfa_langchain_tool."""

import importlib
import sys

implementation = importlib.import_module('petit_lapin_cfa.cfa_langchain_tool')
sys.modules[__name__] = implementation
