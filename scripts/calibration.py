"""Calibration and accuracy tools for human-filled estimate sheets.

    build     Write calibration/examples.json from human-filled sheets (no AI).
    evaluate  Measure accuracy against human estimates, leave-one-out: each
              sheet is estimated with calibration from the OTHER sheets only,
              its human hours are hidden, and the result is compared with them.
              Without --live nothing is sent to the AI provider: the plan and
              its worst-case cost are printed. --live makes paid AI requests and
              stops before --max-cost (USD) could be exceeded.

Usage (from the project root):
    .venv/bin/python scripts/calibration.py build calibration/human_sheets/*.xlsx
    .venv/bin/python scripts/calibration.py evaluate calibration/human_sheets/*.xlsx
    .venv/bin/python scripts/calibration.py evaluate --live --max-cost 0.50 \\
        --repeats 1 --report calibration/accuracy_results.md calibration/human_sheets/*.xlsx
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from openpyxl import load_workbook

from estimation_bot import analyzer, engine
from estimation_bot.config import settings
from estimation_bot.sheet_calibration import build_calibration, examples_from_workbook
from estimation_bot.sheet_layout import parse_workbook
from estimation_bot.standards import ESTIMATED_KINDS


def build(paths: list[Path]) -> int:
    calibration = build_calibration(paths)
    output = ROOT / "calibration" / "examples.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(calibration, indent=2, ensure_ascii=False) + "\n", "utf-8")
    modules = sum(len(sheet["modules"]) for sheet in calibration["sheets"])
    print(f"Wrote {output} with {len(calibration['sheets'])} sheet(s), {modules} module examples.")
    return 0


# --------------------------------------------------------------------------- evaluation


def _human(source: bytes) -> dict:
    """Human hours by module (by position) and technology, plus supporting rows."""
    layouts = parse_workbook(load_workbook(BytesIO(source), data_only=False))
    modules, support = [], {}
    for layout in layouts:
        labels = {column.index: column.label for column in layout.columns}
        for unit in layout.units:
            modules.append(
                {
                    "id": unit.id,
                    "module": unit.module,
                    "hours": {labels[c]: v for c, v in unit.existing.items() if c in labels},
                }
            )
        for kind in ESTIMATED_KINDS:
            row = layout.support.get(kind)
            if row and row.existing:
                support[kind] = sum(row.existing.values())
    return {"modules": modules, "support": support}


def _pct(actual: float, expected: float) -> float | None:
    return None if not expected else round((actual - expected) / expected * 100, 1)


def _metrics(human: dict, estimate) -> dict:
    bot = {line.id: line.hours for line in estimate.lines}
    errors, within, false_cells, missed_cells, human_cells = [], 0, 0, 0, 0
    detail: list[dict] = []
    by_tech_h: dict[str, float] = {}
    by_tech_b: dict[str, float] = {}
    filled = [m for m in human["modules"] if m["hours"]]
    for module in human["modules"]:
        predicted = bot.get(module["id"], {})
        for label in set(module["hours"]) | set(predicted):
            h, b = module["hours"].get(label, 0), predicted.get(label, 0)
            by_tech_h[label] = by_tech_h.get(label, 0) + h
            by_tech_b[label] = by_tech_b.get(label, 0) + b
            human_cells += h > 0
            false_cells += h == 0 and b > 0
            missed_cells += h > 0 and b == 0
        total_h, total_b = sum(module["hours"].values()), sum(predicted.values())
        detail.append({"module": module["module"], "human": total_h, "bot": total_b})
        if total_h:
            error = abs(total_b - total_h) / total_h
            errors.append(error)
            within += error <= 0.25
    dev_h, dev_b = sum(by_tech_h.values()), estimate.development_hours
    return {
        "modules_with_human_hours": len(filled),
        "modules_estimated": sum(1 for m in filled if bot.get(m["id"])),
        "development_human": dev_h,
        "development_bot": dev_b,
        "development_error_pct": _pct(dev_b, dev_h),
        "by_technology": {
            label: {
                "human": by_tech_h[label],
                "bot": by_tech_b.get(label, 0),
                "error_pct": _pct(by_tech_b.get(label, 0), by_tech_h[label]),
            }
            for label in by_tech_h
        },
        "median_module_error_pct": round(statistics.median(errors) * 100, 1) if errors else None,
        "modules_within_25pct": f"{within}/{len(errors)}",
        "hours_in_columns_human_left_empty": false_cells,
        "human_columns_left_empty_by_bot": f"{missed_cells}/{human_cells}",
        "supporting": {
            kind: {"human": human["support"].get(kind), "bot": estimate.supporting.get(kind, 0)}
            for kind in ESTIMATED_KINDS
        },
        "grand_total_bot": estimate.grand_total_hours,
        "ai_calls": estimate.ai_calls,
        "ai_cost_usd": estimate.ai_cost_usd,
        "seconds": estimate.elapsed_seconds,
        "modules": detail,
        "bot_hours_by_module": {line.id: line.hours for line in estimate.lines},
    }


def _as_requirements(human_source: bytes) -> str:
    """The sheet's feature list as plain requirements text (no hours, no structure)."""
    layout = parse_workbook(load_workbook(BytesIO(human_source), data_only=False))[0]
    lines = [*layout.metadata, ""]
    for unit in layout.units:
        lines.append(f"{unit.section} - {unit.module}: {unit.description}".strip())
        lines += [f"  - {name}: {detail}".rstrip(": ") for name, detail in unit.items]
    return "\n".join(lines)


async def _evaluate(
    paths: list[Path], live: bool, max_cost: float, report: Path | None, repeats: int = 0
) -> int:
    sources = {path.name: path.read_bytes() for path in paths}
    if len(sources) < 2:
        print("Leave-one-out evaluation needs at least two human-filled sheets.")
        return 2
    per_run = settings.ai_max_cost_usd_per_workbook or 0.10
    runs = (2 + repeats) * len(sources)  # sheet + text per sheet, plus sheet repeats
    print(
        f"Plan: {len(sources)} sheets, {runs} estimates (sheet and text format each"
        f"{f', {repeats} sheet repeat(s) for consistency' if repeats else ''}), "
        f"about {runs + len(sources)} AI requests; worst case ${runs * per_run:.2f} "
        f"(each estimate is capped at ${per_run:.2f}); stop limit ${max_cost:.2f}."
    )
    if not live:
        print("Dry run: no AI request was made. Add --live to run the paid evaluation.")
        return 0
    spent, results = 0.0, {}
    for name, source in sources.items():
        others = [
            examples_from_workbook(data, other) for other, data in sources.items() if other != name
        ]
        calibration = {"sheets": others}
        human = _human(source)
        for mode in ("sheet", "text", *(f"sheet repeat {n}" for n in range(1, repeats + 1))):
            if spent + per_run > max_cost:
                print(
                    f"Stopped before {name} ({mode}): the next estimate could exceed ${max_cost:.2f}."
                )
                break
            engine.clear_cache()
            analyzer.clear_cache()
            started = time.monotonic()
            try:
                metrics = await _run(mode, name, source, human, calibration, started)
            except Exception as exc:  # noqa: BLE001 - a failed estimate counts at its full cost cap
                spent += per_run
                results[f"{name} [{mode}]"] = {"error": f"{type(exc).__name__}: {exc}"}
                print(f"{name} [{mode}] failed: {type(exc).__name__}: {exc}")
                continue
            spent += metrics["ai_cost_usd"]
            results[f"{name} [{mode}]"] = metrics
            print(json.dumps({f"{name} [{mode}]": metrics}, indent=2))
    print(f"Total AI cost: ${spent:.4f}")
    if report:
        report.write_text(
            "# Accuracy evaluation (leave-one-out)\n\n```json\n"
            + json.dumps(results, indent=2)
            + "\n```\n",
            "utf-8",
        )
        print(f"Wrote {report}")
    return 0


async def _run(mode: str, name: str, source: bytes, human: dict, calibration: dict, started):
    if mode.startswith("sheet"):
        outcome = await engine.estimate_sheet(
            source, filename=name, recalculate=True, calibration=calibration
        )
        return _metrics(human, outcome.estimate)
    else:
        outcome = await engine.estimate_requirements(
            _as_requirements(source), calibration=calibration
        )
        estimate = outcome.estimate
        metrics = {
            "development_bot": estimate.development_hours,
            "development_human": sum(sum(m["hours"].values()) for m in human["modules"]),
            "grand_total_bot": estimate.grand_total_hours,
            "modules_found": len(estimate.lines),
            "supporting": estimate.supporting,
            "ai_calls": estimate.ai_calls,
            "ai_cost_usd": estimate.ai_cost_usd,
            "seconds": round(time.monotonic() - started, 1),
        }
        metrics["development_error_pct"] = _pct(
            metrics["development_bot"], metrics["development_human"]
        )
        return metrics


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    build_cmd = commands.add_parser("build")
    build_cmd.add_argument("sheets", nargs="+", type=Path)
    evaluate_cmd = commands.add_parser("evaluate")
    evaluate_cmd.add_argument("sheets", nargs="+", type=Path)
    evaluate_cmd.add_argument("--live", action="store_true", help="make paid AI requests")
    evaluate_cmd.add_argument("--max-cost", type=float, default=1.00)
    evaluate_cmd.add_argument("--report", type=Path)
    evaluate_cmd.add_argument(
        "--repeats", type=int, default=0, help="re-run each sheet estimate to measure consistency"
    )
    args = parser.parse_args(argv)
    if args.command == "build":
        return build(args.sheets)
    return asyncio.run(_evaluate(args.sheets, args.live, args.max_cost, args.report, args.repeats))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
