"""Investment Specialist deterministic runtime (SPEC v0.10).

The directory name ``investment-specialist`` contains a hyphen, so this package
is not importable as ``agents.investment_specialist``; invoke the CLI by file
path (``agents/investment-specialist/runtime/cli.py``) and load modules by
path in tests. This ``__init__`` exists so the runtime folder can also act as
a package root when loaded via importlib in test harnesses.
"""
