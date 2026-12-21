"""
AI Personal Fitness Trainer - Test Suite Package
"""

import sys
from pathlib import Path

# Put the source checkout's package and the repository root first on sys.path, so
# tests run on this code even when a copy of the package is installed.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
for folder in (PROJECT_ROOT, PROJECT_ROOT / "src"):
    sys.path.insert(0, str(folder))
