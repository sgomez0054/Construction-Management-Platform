"""Read top-level declarations out of dashboard.html so tests can run the real
functions in node.

Top-level functions start at column 0 and end with `}` at column 0; the
extractor relies on that and fails loudly if a name is not found.
"""
from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[2] / "dashboard.html"


def _extract(lines, name, kind):
    prefix = f"{kind} {name}" + ("(" if kind == "function" else " =")
    for i, line in enumerate(lines):
        if not line.startswith(prefix):
            continue
        if line.count("{") == line.count("}") and line.count("[") == line.count("]"):
            return line
        for j in range(i + 1, len(lines)):
            if lines[j] in ("}", "};", "];"):
                return "\n".join(lines[i:j + 1])
        break
    raise AssertionError(f"{kind} {name} not found at column 0 in dashboard.html")
