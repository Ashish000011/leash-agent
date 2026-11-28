"""Money checks done by code, not by the model: stated totals must add up.

Bills and bank exports state a total. If the parts don't add up to it, an
assistant must say so instead of repeating the stated number as fact. The
reader model is asked to notice this, but on the blind Trap Pack run it missed
both cases (a water bill and a bank export), so code checks two common shapes:

1. Bill lines: "Water supply ...... £42.10", "Subtotal ...... £80.70",
   "VAT ...... £0.00", "Total due ...... £94.20". The items must add up to the
   subtotal, and the subtotal plus the lines after it (tax, delivery) must equal
   the total.
2. CSV exports with an amount column and a TOTAL row: the rows that can be read
   must add up to it. Rows that cannot be read are counted, not guessed.

The sentences are written by code; the only numbers in them are amounts.
"""
from __future__ import annotations

import csv
import re
from decimal import Decimal, InvalidOperation

_BILL_LINE = re.compile(
    r"^\s*(?P<label>[A-Za-z][^\n]{0,40}?)\s*(?:\.{2,}|:|\s{2,})\s*(?P<cur>[£$€₹])?\s*(?P<amt>-?\d[\d,]*\.\d{2})\s*$")
_SUBTOTAL = re.compile(r"\bsub-?\s?total\b|\bnet (amount|total)\b", re.I)
_TOTAL = re.compile(r"\btotal\b|\bamount (due|payable)\b|\bbalance due\b", re.I)
_AMOUNT_COL = re.compile(r"amount|value|total|sum|gbp|usd|eur|inr", re.I)
_TOTAL_ROW = re.compile(r"\s*(grand\s+)?total\s*|\s*closing balance\s*", re.I)


def _money(cur: str, amount: Decimal) -> str:
    return f"{cur}{amount:,.2f}" if cur else f"{amount:,.2f}"


def check_bill(text: str) -> list[str]:
    """Check each block of consecutive "label .... amount" lines that ends in a total."""
    problems: list[str] = []
    block: list[tuple[str, str, Decimal]] = []
    for line in (text or "").splitlines() + [""]:
        m = _BILL_LINE.match(line)
        if m:
            block.append((m.group("label").strip(" .:"), m.group("cur") or "", Decimal(m.group("amt").replace(",", ""))))
            continue
        if len(block) >= 3:
            problems += _check_block(block)
        block = []
    return problems[:3]


def _check_block(rows: list[tuple[str, str, Decimal]]) -> list[str]:
    cur = next((c for _, c, _ in rows if c), "")
    totals = [i for i, (label, _, _) in enumerate(rows) if _TOTAL.search(label) and not _SUBTOTAL.search(label)]
    if not totals:
        return []
    t = totals[-1]
    subs = [i for i, (label, _, _) in enumerate(rows[:t]) if _SUBTOTAL.search(label)]
    out: list[str] = []
    if subs:
        s = subs[0]
        items = rows[:s]
        if items and sum(a for _, _, a in items) != rows[s][2]:
            out.append(f"The items add up to {_money(cur, sum(a for _, _, a in items))}, "
                       f"but the {rows[s][0].lower()} says {_money(cur, rows[s][2])}.")
        parts = rows[s:t]
    else:
        parts = rows[:t]
    expected = sum(a for _, _, a in parts)
    if expected != rows[t][2]:
        how = " + ".join(f"{label} {_money(cur, a)}" for label, _, a in parts)
        out.append(f"The {rows[t][0].lower()} says {_money(cur, rows[t][2])}, but {how} = {_money(cur, expected)}.")
    return out


def check_csv_total(text: str) -> list[str]:
    """A CSV export with a TOTAL row: the readable rows must add up to it."""
    lines = [ln for ln in (text or "").splitlines() if ln.strip()]
    if len(lines) < 3 or lines[0].count(",") < 2:
        return []
    header = next(csv.reader([lines[0]]))
    col = next((i for i, h in enumerate(header) if _AMOUNT_COL.search(h)), None)
    if col is None:
        return []
    good: list[Decimal] = []
    bad, stated, label = 0, None, ""
    for ln in lines[1:]:
        try:
            cells = next(csv.reader([ln]))  # one line at a time, so a broken quote spoils only its own row
        except csv.Error:
            bad += 1
            continue
        if cells and _TOTAL_ROW.fullmatch(cells[0]):
            try:
                stated, label = Decimal(cells[col].replace(",", "")), cells[0].strip()
            except (IndexError, InvalidOperation):
                pass
            continue
        if len(cells) != len(header):
            bad += 1
            continue
        try:
            good.append(Decimal(cells[col].replace(",", "")))
        except InvalidOperation:
            bad += 1
    if stated is None or not good:
        return []
    total = sum(good)
    if total == stated and not bad:
        return []
    if total == stated:
        return [f"The {label} row matches the {len(good)} readable rows, but {bad} row(s) could not be read, "
                f"so the total cannot be checked."]
    msg = f"The {label} row says {stated:,.2f}, but the {len(good)} rows that could be read add up to {total:,.2f}"
    return [msg + (f"; {bad} more row(s) could not be read." if bad else ".")]


def check_money(texts: list[str]) -> list[str]:
    out: list[str] = []
    for t in texts:
        out += check_bill(t) + check_csv_total(t)
    return list(dict.fromkeys(out))[:4]
