# CI runs plain `pytest -q` from backend/, which does not put backend/ on the
# import path. Every test imports backend modules, so add it once here.
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
