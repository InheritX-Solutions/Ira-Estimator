"""Build calibration/examples.json from human-filled estimate sheets.

Usage (from the project root):
    .venv/bin/python scripts/build_calibration.py calibration/human_sheets/*.xlsx

Each sheet must already contain human hours. Hours are stored by column role, so
examples work for projects with a different technology stack. Re-run this after
adding new filled sheets; no code change is needed. No AI request is made.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from estimation_bot.sheet_calibration import build_calibration


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    paths = [Path(item) for item in argv]
    calibration = build_calibration(paths)
    output = Path(__file__).resolve().parents[1] / "calibration" / "examples.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(calibration, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    modules = sum(len(sheet["modules"]) for sheet in calibration["sheets"])
    print(f"Wrote {output} with {len(calibration['sheets'])} sheet(s), {modules} module examples.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
