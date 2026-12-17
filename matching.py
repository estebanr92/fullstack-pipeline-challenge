"""Phase 2 - matching: partial result -> final result.

    match_rfq(partial) -> dict

Fills in, for every line, the Ridgeline part number and how sure we are of it.
No LLM is involved: every part number returned comes from products.csv.

Stages, in order, stopping at the first one that matches:
    1. ridgeline_part_number  the customer wrote an RL number that is in the catalog
    2. cross_reference        the customer wrote a competitor code listed in cross_reference.csv
    3. description            keyword scoring of the line's description against the catalog
                              (a tie between products, or a "same as last order" line,
                              returns no part number: the candidates go in the note)

Confidence values are starting heuristics (not calibrated probabilities); tune them
against the evaluation. A line needs review when it has no match, its confidence is
below REVIEW_THRESHOLD, or it carries any flag not listed in INFO_FLAGS.

Output line:
    line, as_written, quantity, unit, ridgeline_part_number, match_method,
    confidence, needs_review, flags [, note]
Unknown values are null. On a match, `unit` is Ridgeline's unit for the part (the
customer's unit is kept, with a unit_mismatch flag, only when it truly differs). A line
flagged unit_unclear keeps a null unit instead of getting the catalog unit. The temporary extraction fields (extraction.TEMP_LINE_FIELDS)
are removed here.
"""

from __future__ import annotations

import csv
import functools
import math
import re
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PRODUCTS_CSV = ROOT / "products.csv"
CROSS_REFERENCE_CSV = ROOT / "cross_reference.csv"

REVIEW_THRESHOLD = 0.85

# Confidence
CONF_RL_NUMBER = 0.98
CONF_CROSS_REFERENCE = 0.95
PENALTY_DISCONTINUED = 0.15      # the part was replaced by its successor
PENALTY_DUPLICATE = 0.30         # the sheet maps this code to several parts; we took the first
PENALTY_DESCRIPTION_CONFLICT = 0.35
PENALTY_UNKNOWN_CODE = 0.10      # description match on a line whose code we could not resolve
PENALTY_VERIFICATION = 0.05      # missing or old last_verified date
CONF_DESCRIPTION_CAP = 0.90
MIN_DESCRIPTION_COVERAGE = 0.60  # below this, no description match is returned
CLEAR_MARGIN = 0.20              # lead over the runner-up that counts as a clear winner
TIE_MARGIN = 0.03                # a smaller lead than this is a tie: no part number is returned
UNIT_BONUS = 0.05                # a candidate sold in the unit the customer asked for ranks higher
STALE_DAYS = 730                 # older than this, relative to the newest date in the sheet

# cross_reference.csv notes -> (confidence penalty, flag)
XREF_NOTES = {
    "close sub": (0.15, "close_sub"),
    "pkg qty differs": (0.10, "pkg_qty_differs"),
    "check thickness": (0.10, "check_thickness"),
}

# Flags that do not by themselves force a human look. Any other flag does.
INFO_FLAGS = frozenset({
    "refers_to_other_line", "revised_in_thread", "substitute_requested",
    "optional_item", "xref_unverified", "xref_stale",
})

# Customer units that mean one catalog unit (a 5-gallon PAIL is sold as 1 EA)
UNIT_EQUIVALENTS = {"PAIL": "EA"}

# Description matching vocabulary (applied after lower-casing and plural stripping)
SYNONYMS = {
    "brg": "bearing", "hyd": "hydraulic", "gr": "grade", "bolt": "screw", "gal": "gallon",
    "ss": "stainless", "thk": "thick", "elem": "element",
}
STOPWORDS = frozenset({"x", "in", "of", "the", "and", "for", "with", "an"})


# --------------------------------------------------------------------------
# Data
# --------------------------------------------------------------------------

def _norm_code(code: str) -> str:
    """'nf-220418', 'NF 220418' and 'NF220418' are the same code."""
    return re.sub(r"[^A-Z0-9]", "", code.upper())


@functools.lru_cache(maxsize=1)
def _catalog() -> dict[str, dict]:
    with PRODUCTS_CSV.open(newline="", encoding="utf-8") as fh:
        return {row["part_number"]: row for row in csv.DictReader(fh)}


@functools.lru_cache(maxsize=1)
def _cross_reference() -> tuple[dict[str, list[dict]], date]:
    """(normalized competitor code -> rows in file order, newest last_verified date)."""
    by_code: dict[str, list[dict]] = {}
    newest = date.min
    with CROSS_REFERENCE_CSV.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            by_code.setdefault(_norm_code(row["competitor_part_number"]), []).append(row)
            if row["last_verified"]:
                newest = max(newest, date.fromisoformat(row["last_verified"]))
    return by_code, newest


# --------------------------------------------------------------------------
# Description scoring
# --------------------------------------------------------------------------

def _tokens(text: str) -> list[str]:
    """Words and numbers, plus joined letter+digit pairs so 'AW 46' == 'AW46' and 'A 42' == 'A42'."""
    text = re.sub(r"(\d+)\s+(\d+/\d+)", r"\1-\2", text.lower())  # '1 1/2' -> '1-1/2'
    words = []
    for token in re.findall(r"\d+-\d+/\d+|\d+/\d+|\d+(?:\.\d+)?|[a-z]+", text):
        if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
            token = token[:-1]
        token = SYNONYMS.get(token, token)
        if token not in STOPWORDS:
            words.append(token)

    joined = [
        a + b for a, b in zip(words, words[1:])
        if (a.isalpha() and b.isdigit()) or (a.isdigit() and b.isalpha())
    ]
    return words + joined


def _is_number(token: str) -> bool:
    return token[0].isdigit() and not any(c.isalpha() for c in token)


@functools.lru_cache(maxsize=1)
def _index() -> tuple[dict[str, set[str]], dict[str, float]]:
    """(part number -> description tokens, token -> idf weight)."""
    docs = {pn: set(_tokens(row["description"])) for pn, row in _catalog().items()}
    n = len(docs)
    df: dict[str, int] = {}
    for tokens in docs.values():
        for token in tokens:
            df[token] = df.get(token, 0) + 1
    return docs, {token: math.log((n + 1) / (count + 1)) + 1 for token, count in df.items()}


def _numbers_conflict(description: str, part_number: str) -> bool:
    """True when the description has a number the catalog entry's description lacks."""
    wanted = {t for t in _tokens(description) if _is_number(t)}
    return not wanted <= _index()[0][part_number]


def _score_candidates(description: str, unit: str | None) -> list[tuple[float, float, str]]:
    """[(rank score, coverage, part number)] best first. Every number in the query must be in the entry."""
    docs, idf = _index()
    query = set(_tokens(description))
    numbers = {t for t in query if _is_number(t)}
    total = sum(idf.get(t, 1.0) for t in query)
    if not query or total == 0:
        return []

    scored = []
    for pn, tokens in docs.items():
        if not numbers <= tokens:
            continue
        coverage = sum(idf.get(t, 1.0) for t in query if t in tokens) / total
        bonus = UNIT_BONUS if unit and _catalog()[pn]["unit"] == unit else 0.0
        scored.append((coverage + bonus, coverage, pn))
    return sorted(scored, key=lambda item: (-item[0], item[2]))  # best first; ties go to the lower part number


# --------------------------------------------------------------------------
# Stages. Each returns a dict {part_number, method, confidence, flags, note} or None.
# --------------------------------------------------------------------------

def _result(part_number: str, method: str, confidence: float, flags: list[str], notes: list[str]) -> dict:
    """Resolve a discontinued part to its replacement before returning."""
    product = _catalog()[part_number]
    if product["status"] != "active" and product["replaced_by"] in _catalog():
        replacement = product["replaced_by"]
        notes.append(f"{part_number} is discontinued; replaced by {replacement}")
        flags.append("discontinued_replaced")
        confidence -= PENALTY_DISCONTINUED
        part_number = replacement
    return {"part_number": part_number, "method": method, "confidence": confidence, "flags": flags, "note": notes}


def _stage_ridgeline_number(code_norm: str) -> dict | None:
    if code_norm in _catalog():
        return _result(code_norm, "ridgeline_part_number", CONF_RL_NUMBER, [], [])
    return None


def _stage_cross_reference(code_norm: str, description: str | None) -> dict | None:
    by_code, newest = _cross_reference()
    rows = by_code.get(code_norm)
    if not rows:
        return None

    row = rows[0]  # when the sheet lists several parts for one code, the first row wins
    confidence = CONF_CROSS_REFERENCE
    flags: list[str] = []
    notes: list[str] = []

    if len({r["ridgeline_part_number"] for r in rows}) > 1:
        others = sorted({r["ridgeline_part_number"] for r in rows} - {row["ridgeline_part_number"]})
        flags.append("duplicate_cross_reference")
        notes.append(f"cross-reference also lists {', '.join(others)} for this code")
        confidence -= PENALTY_DUPLICATE

    for xref_note in (row["notes"] or "").split(";"):
        xref_note = xref_note.strip().lower()
        if xref_note in XREF_NOTES:
            penalty, flag = XREF_NOTES[xref_note]
            flags.append(flag)
            confidence -= penalty
        elif xref_note and not xref_note.startswith("dup"):
            flags.append("check_cross_reference_note")
            notes.append(f"cross-reference note: {xref_note}")
            confidence -= 0.05

    if not row["last_verified"]:
        flags.append("xref_unverified")
        confidence -= PENALTY_VERIFICATION
    elif (newest - date.fromisoformat(row["last_verified"])).days > STALE_DAYS:
        flags.append("xref_stale")
        confidence -= PENALTY_VERIFICATION

    if description and _numbers_conflict(description, row["ridgeline_part_number"]):
        flags.append("description_mismatch")
        confidence -= PENALTY_DESCRIPTION_CONFLICT

    return _result(row["ridgeline_part_number"], "cross_reference", confidence, flags, notes)


def _stage_description(description: str, unit: str | None, penalty: float) -> dict | None:
    candidates = _score_candidates(description, unit)
    if not candidates or candidates[0][1] < MIN_DESCRIPTION_COVERAGE:
        return None

    rank, coverage, part_number = candidates[0]
    margin = rank - candidates[1][0] if len(candidates) > 1 else 1.0

    # A tie is a coin flip: return the tied candidates for the human, not a part number.
    if margin < TIE_MARGIN:
        return {"tied": [pn for score, _, pn in candidates[:4] if rank - score < TIE_MARGIN]}

    # Full confidence needs both good coverage of the description and a clear winner.
    # An exact tie between two products is a coin flip, so it lands near 0.5.
    coverage_factor = 0.70 + 0.30 * min(coverage, 1.0)
    margin_factor = 0.55 + 0.45 * min(margin / CLEAR_MARGIN, 1.0)
    confidence = CONF_DESCRIPTION_CAP * coverage_factor * margin_factor - penalty

    flags = ["not_in_cross_reference"] if penalty else []
    notes = []
    close = [pn for score, _, pn in candidates[1:4] if rank - score < CLEAR_MARGIN / 2]
    if close:
        flags.append("close_candidates")
        notes.append(f"other close candidates: {', '.join(close)}")
    return _result(part_number, "description", confidence, flags, notes)


# --------------------------------------------------------------------------
# Per line / per RFQ
# --------------------------------------------------------------------------

def _add(flags: list[str], *new: str) -> None:
    for flag in new:
        if flag not in flags:
            flags.append(flag)


def _match_line(line: dict) -> dict:
    flags = list(line.get("flags") or [])
    code = (line.get("part_number_as_written") or "").strip()
    description = (line.get("description") or "").strip() or None
    customer_unit = line.get("unit")
    unit = customer_unit  # becomes the catalog unit once a part is matched

    match = None
    code_unresolved = False
    if code:
        code_norm = _norm_code(code)
        match = _stage_ridgeline_number(code_norm) or _stage_cross_reference(code_norm, description)
        if match is None:
            code_unresolved = True
            _add(flags, "unknown_part_number")
    # "Same as last order" cannot be resolved from the text, so it is never searched.
    prior_order = "references_prior_order" in flags
    searched = match is None and bool(description) and not prior_order
    tied: list[str] = []
    if searched:
        found = _stage_description(description, customer_unit, PENALTY_UNKNOWN_CODE if code_unresolved else 0.0)
        if found and "tied" in found:
            tied = found["tied"]
        else:
            match = found

    notes = [line["note"]] if line.get("note") else []
    part_number = method = confidence = None
    if match is None:
        _add(flags, "no_match")
        if tied:
            _add(flags, "close_candidates")
            notes.append(f"could not choose between: {', '.join(tied)}")
        elif prior_order:
            notes.append("refers to a previous order; no order history available")
        elif searched:  # we searched the catalog by description and found nothing close
            _add(flags, "not_carried")
    else:
        part_number, method = match["part_number"], match["method"]
        confidence = round(min(1.0, max(0.0, match["confidence"])), 2)
        _add(flags, *match["flags"])
        notes += match["note"]
        # The output unit is Ridgeline's unit for the matched part.
        product_unit = _catalog()[part_number]["unit"]
        if customer_unit is None and "unit_unclear" in flags:
            pass  # the customer's unit is unclear ("we usually get boxes"): leave it null for a person to set
        elif customer_unit is None or customer_unit == product_unit:
            unit = product_unit
        elif UNIT_EQUIVALENTS.get(customer_unit) == product_unit:
            unit = product_unit
            notes.append(f"customer unit {customer_unit} treated as {product_unit}")
        else:  # a real difference: keep what the customer wrote, since the quantity is in that unit
            _add(flags, "unit_mismatch")
            notes.append(f"customer unit {customer_unit}; catalog unit {product_unit}")

    needs_review = (
        part_number is None
        or confidence < REVIEW_THRESHOLD
        or any(flag not in INFO_FLAGS for flag in flags)
    )

    out = {
        "line": line.get("line"),
        "as_written": line.get("as_written"),
        "quantity": line.get("quantity"),
        "unit": unit,
        "ridgeline_part_number": part_number,
        "match_method": method,
        "confidence": confidence,
        "needs_review": needs_review,
        "flags": flags,
    }
    if notes:
        out["note"] = "; ".join(notes)
    return out


def match_rfq(partial: dict) -> dict:
    """Complete every line of an extraction result. Pure function: `partial` is not modified."""
    result = {k: v for k, v in partial.items() if k != "lines"}
    result["lines"] = [_match_line(line) for line in partial.get("lines") or []]
    return result
