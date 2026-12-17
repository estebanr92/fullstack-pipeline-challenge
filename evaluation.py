#!/usr/bin/env python3
"""Phase 3 - evaluation: compare outputs/ with answer_key/ and write evaluation/results.json.

Only the RFQs that have an answer key are evaluated (rfq_01, rfq_02, rfq_03). Nothing here
calls the API: it reads outputs/<rfq>.json and answer_key/<rfq>.json, so a run is free and
repeatable. Re-run pipeline.py first if you want fresh outputs.

Metrics (lines are paired by line number)
    extraction_accuracy  share of key lines whose quantity AND unit are both right.
                         A quote line is unusable if either is wrong. Compared on the final
                         output, where `unit` is Ridgeline's unit for the matched part.
    match_precision      correct part numbers / part numbers returned.
                         A part returned where the key expects none counts as wrong.
    match_recall         correct part numbers / part numbers the key expects.
    additional_metrics   customer id, quantity alone, unit alone, line count, as_written
                         coverage, method agreement, unmatched-when-it-should-be, review
                         load, expected key flags found, and a threshold sweep.

Usage:
    python evaluation.py
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import matching

ROOT = Path(__file__).resolve().parent
ANSWER_KEY_DIR = ROOT / "answer_key"
OUTPUTS_DIR = ROOT / "outputs"
RESULTS_PATH = ROOT / "evaluation" / "results.json"

SWEEP_THRESHOLDS = (0.50, 0.60, 0.70, 0.75, 0.80, 0.85, 0.90, 0.95)

# Key flag -> the flag our pipeline uses for the same thing.
# "needs_human_review" has no flag of its own: it means needs_review must be true.
KEY_FLAG_ALIASES = {"discontinued_replaced": "discontinued_replaced", "not_carried": "not_carried"}


def _ratio(numerator: int, denominator: int) -> float:
    return round(numerator / denominator, 4) if denominator else 0.0


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+|[0-9]+", (text or "").lower()))


def _same_unit(a, b) -> bool:
    return str(a or "").upper() == str(b or "").upper()


# --------------------------------------------------------------------------
# Pairing key lines with output lines
# --------------------------------------------------------------------------

def _load_rows(key_dir: Path, out_dir: Path) -> tuple[list[dict], list[dict], list[str]]:
    """Return (line rows, per-RFQ rows, RFQs with a missing output file)."""
    rows, rfqs, missing = [], [], []
    for key_path in sorted(key_dir.glob("*.json")):
        stem = key_path.stem
        key = json.loads(key_path.read_text(encoding="utf-8"))
        out_path = out_dir / f"{stem}.json"
        if out_path.is_file():
            out = json.loads(out_path.read_text(encoding="utf-8"))
        else:
            out = {"customer_id": None, "lines": []}
            missing.append(stem)

        out_lines = {line.get("line"): line for line in out.get("lines", [])}
        rfqs.append({
            "rfq": stem,
            "customer_ok": key.get("customer_id") == out.get("customer_id"),
            "line_count_ok": len(key["lines"]) == len(out.get("lines", [])),
        })

        for kline in key["lines"]:
            oline = out_lines.get(kline["line"], {})
            flags = oline.get("flags") or []
            kflags = kline.get("flags") or []
            rows.append({
                "rfq": stem,
                "line": kline["line"],
                "expected": kline.get("expected_part_number"),
                "predicted": oline.get("ridgeline_part_number"),
                "confidence": oline.get("confidence"),
                "needs_review": oline.get("needs_review", True),  # a missing line needs a human
                "flags": flags,
                "key_flags": kflags,
                "quantity_ok": oline.get("quantity") == kline.get("quantity"),
                "unit_ok": _same_unit(oline.get("unit"), kline.get("unit")),
                "quantity": (kline.get("quantity"), oline.get("quantity")),
                "unit": (kline.get("unit"), oline.get("unit")),
                "method_ok": oline.get("match_method") == kline.get("match_method"),
                "as_written_ok": _tokens(kline.get("as_written")) <= _tokens(oline.get("as_written")),
                "key_flags_found": all(
                    oline.get("needs_review", True) if f == "needs_human_review" else KEY_FLAG_ALIASES.get(f, f) in flags
                    for f in kflags
                ),
            })
    return rows, rfqs, missing


# --------------------------------------------------------------------------
# Review gate (what the threshold controls)
# --------------------------------------------------------------------------

def _review_at(row: dict, threshold: float) -> bool:
    """Same rule as matching.py, re-evaluated at another threshold."""
    return (
        row["predicted"] is None
        or row["confidence"] is None
        or row["confidence"] < threshold
        or any(flag not in matching.INFO_FLAGS for flag in row["flags"])
    )


def _gate_stats(rows: list[dict], review) -> dict:
    """Review load and safety for one review rule. `review(row) -> bool`."""
    auto = [r for r in rows if not review(r)]
    must_review = [r for r in rows if r["expected"] is None or r["key_flags"]]
    return {
        "auto_accepted": len(auto),
        "auto_accepted_wrong": sum(1 for r in auto if r["predicted"] != r["expected"]),
        "review_rate": _ratio(len(rows) - len(auto), len(rows)),
        "correct_matches_sent_to_review": sum(1 for r in rows if r["predicted"] and r["predicted"] == r["expected"] and review(r)),
        "must_review_caught": _ratio(sum(1 for r in must_review if review(r)), len(must_review)),
    }


def _confidence_gap(rows: list[dict]) -> dict:
    """Do risky matches and clean matches separate on confidence? Where does the threshold sit?"""
    matched = [r for r in rows if r["predicted"] and r["confidence"] is not None]
    risky = [r["confidence"] for r in matched if any(f not in matching.INFO_FLAGS for f in r["flags"])]
    clean = [r["confidence"] for r in matched if not any(f not in matching.INFO_FLAGS for f in r["flags"])]
    top_risky, low_clean = (max(risky) if risky else None), (min(clean) if clean else None)
    return {
        "highest_confidence_with_risk_flag": top_risky,
        "lowest_confidence_without_risk_flag": low_clean,
        "threshold_inside_gap": bool(top_risky is not None and low_clean is not None and top_risky < matching.REVIEW_THRESHOLD <= low_clean),
    }


# --------------------------------------------------------------------------
# Evaluate
# --------------------------------------------------------------------------

def evaluate(key_dir: Path = ANSWER_KEY_DIR, out_dir: Path = OUTPUTS_DIR) -> tuple[dict, list[dict]]:
    """Return (results.json content, line rows)."""
    rows, rfqs, missing = _load_rows(key_dir, out_dir)
    n = len(rows)

    tp = sum(1 for r in rows if r["predicted"] and r["predicted"] == r["expected"])
    returned = sum(1 for r in rows if r["predicted"])
    expected = sum(1 for r in rows if r["expected"])
    unmatched_rows = [r for r in rows if r["expected"] is None]

    errors = []
    for r in rows:
        where = f"{r['rfq']} line {r['line']}"
        if r["predicted"] != r["expected"]:
            errors.append(f"{where}: part number expected {r['expected']}, got {r['predicted']}")
        if not r["quantity_ok"]:
            errors.append(f"{where}: quantity expected {r['quantity'][0]}, got {r['quantity'][1]}")
        if not r["unit_ok"]:
            errors.append(f"{where}: unit expected {r['unit'][0]}, got {r['unit'][1]}")

    current_rule = lambda r: _review_at(r, matching.REVIEW_THRESHOLD)  # noqa: E731
    stored_agrees = all(current_rule(r) == r["needs_review"] for r in rows)

    results = {
        "threshold": matching.REVIEW_THRESHOLD,
        "extraction_accuracy": _ratio(sum(1 for r in rows if r["quantity_ok"] and r["unit_ok"]), n),
        "match_precision": _ratio(tp, returned),
        "match_recall": _ratio(tp, expected),
        "additional_metrics": {
            "rfqs_evaluated": len(rfqs),
            "lines_evaluated": n,
            "missing_output_files": missing,
            "customer_id_accuracy": _ratio(sum(r["customer_ok"] for r in rfqs), len(rfqs)),
            "line_count_accuracy": _ratio(sum(r["line_count_ok"] for r in rfqs), len(rfqs)),
            "quantity_accuracy": _ratio(sum(r["quantity_ok"] for r in rows), n),
            "unit_accuracy": _ratio(sum(r["unit_ok"] for r in rows), n),
            "as_written_coverage": _ratio(sum(r["as_written_ok"] for r in rows), n),
            "match_method_agreement": _ratio(sum(r["method_ok"] for r in rows), n),
            "unmatched_when_key_expects_none": _ratio(sum(1 for r in unmatched_rows if r["predicted"] is None), len(unmatched_rows)),
            "key_flags_found": _ratio(sum(r["key_flags_found"] for r in rows if r["key_flags"]), sum(1 for r in rows if r["key_flags"])),
            "review_at_threshold": _gate_stats(rows, current_rule),
            "stored_needs_review_matches_threshold": stored_agrees,
            "confidence_gap": _confidence_gap(rows),
            "threshold_sweep": {f"{t:.2f}": _gate_stats(rows, lambda r, t=t: _review_at(r, t)) for t in SWEEP_THRESHOLDS},
            "errors": errors,
        },
    }
    return results, rows


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------

def print_report(results: dict) -> None:
    extra = results["additional_metrics"]
    print(f"Evaluated {extra['lines_evaluated']} lines in {extra['rfqs_evaluated']} RFQs (answer keys only)\n")
    print(f"  extraction_accuracy  {results['extraction_accuracy']:.4f}   (quantity and unit both right)")
    print(f"  match_precision      {results['match_precision']:.4f}")
    print(f"  match_recall         {results['match_recall']:.4f}")
    print(f"  threshold            {results['threshold']}\n")
    for name in ("customer_id_accuracy", "line_count_accuracy", "quantity_accuracy", "unit_accuracy", "as_written_coverage",
                 "match_method_agreement", "unmatched_when_key_expects_none", "key_flags_found"):
        print(f"  {name:<34}{extra[name]:.4f}")

    gate = extra["review_at_threshold"]
    print(f"\n  At threshold {results['threshold']}: {gate['auto_accepted']} auto-accepted ({gate['auto_accepted_wrong']} wrong), "
          f"review rate {gate['review_rate']:.2f}, {gate['correct_matches_sent_to_review']} correct matches sent to review, "
          f"must-review lines caught {gate['must_review_caught']:.2f}")
    gap = extra["confidence_gap"]
    print(f"  Risk-flagged matches reach {gap['highest_confidence_with_risk_flag']}; clean matches start at "
          f"{gap['lowest_confidence_without_risk_flag']}; threshold inside the gap: {gap['threshold_inside_gap']}")
    if not extra["stored_needs_review_matches_threshold"]:
        print("  WARNING: outputs/ were not produced with the current REVIEW_THRESHOLD; re-run pipeline.py.")

    print("\n  threshold sweep   auto-accepted  wrong  review-rate  correct-sent-to-review  must-review-caught")
    for t, s in extra["threshold_sweep"].items():
        print(f"  {t:>14}   {s['auto_accepted']:>12}  {s['auto_accepted_wrong']:>5}  {s['review_rate']:>11.2f}  "
              f"{s['correct_matches_sent_to_review']:>22}  {s['must_review_caught']:>18.2f}")

    print(f"\n  Errors ({len(extra['errors'])}):" if extra["errors"] else "\n  Errors: none")
    for error in extra["errors"]:
        print(f"    - {error}")


def main() -> int:
    results, _ = evaluate()
    print_report(results)
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    print(f"\nWrote {RESULTS_PATH.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
