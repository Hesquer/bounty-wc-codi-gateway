"""Pytest configuration aligning module imports with AWS Lambda runtime."""

from __future__ import annotations

import sys
from pathlib import Path

_LAMBDAS_DIR = str(Path(__file__).resolve().parents[1] / "lambdas")
if _LAMBDAS_DIR not in sys.path:
    sys.path.insert(0, _LAMBDAS_DIR)
