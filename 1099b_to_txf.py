#!/usr/bin/env python3
"""
1099-B PDF to TXF Converter
Converts a consolidated 1099 PDF's 1099-B section into a TXF file
suitable for import into H&R Block tax software.

Handles:
  - Short-term covered (Box A / Form 8949 Part I)
  - Long-term covered  (Box D / Form 8949 Part II)

Usage:
  python 1099b_to_txf.py <input.pdf> [output.txf]  [--tt] [--swap|--no-swap]

Requirements:
  pip install pdfplumber
"""

import re
import sys
import datetime
from dataclasses import dataclass, field
from typing import Optional
import pdfplumber


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Transaction:
    description: str
    quantity: str
    date_acquired: str       # MM/DD/YY raw string from PDF
    date_sold: str           # MM/DD/YY raw string from PDF
    proceeds: float
    cost_basis: float
    accrued_mkt_discount: float
    wash_sale_disallowed: float
    gain_loss: float
    fed_tax_withheld: float
    term: str                # "short" or "long"
    cusip: str = ""
    symbol: str = ""


# ---------------------------------------------------------------------------
# PDF parsing — shared utilities
# ---------------------------------------------------------------------------

DATE_RE = r'\d{2}/\d{2}/\d{2,4}'

# Broker-specific money formats
MONEY_WITH_DOLLAR = r'\(\$[\d,]+\.\d{2}\)|\$[\d,]+\.\d{2}'   # $1,234.56 or ($1.23)
MONEY_NO_DOLLAR   = r'-?[\d,]+\.\d{2}'                         # 1234.56 or -1234.56

SHORT_TERM_SECTION_RE = re.compile(r'short.term.*(?:covered|basis is reported)', re.IGNORECASE)
LONG_TERM_SECTION_RE  = re.compile(r'long.term.*(?:covered|basis is reported)',  re.IGNORECASE)


def parse_money(s: str) -> float:
    """Convert '$1,234.56', '($1,234.56)', '1234.56', or '-1234.56' to float."""
    s = s.strip()
    negative = s.startswith('(') or s.startswith('-')
    s = s.replace('(', '').replace(')', '').replace('$', '').replace(',', '').replace('-', '')
    return -float(s) if negative else float(s)


def normalize_date(d: str) -> str:
    """Convert MM/DD/YY or MM/DD/YYYY to MM/DD/YYYY for TXF.
    Non-date strings like 'various' are returned unchanged."""
    parts = d.split('/')
    if len(parts) != 3:
        return d   # pass through 'various' or any other non-date string
    if len(parts[2]) == 2:
        year = int(parts[2])
        parts[2] = str(2000 + year if year <= 50 else 1900 + year)
    return '/'.join(parts)


# ---------------------------------------------------------------------------
# Broker A parser  (e.g. Schwab / original format)
#   Security header:  NAME  CUSIP: XXXXXXXXX  Symbol: XXX
#   Transaction row:  qty  MM/DD/YY  MM/DD/YY  $proc  $basis  $amd  $wash  $gl  $tax
# ---------------------------------------------------------------------------

BROKER_A_HEADER_RE = re.compile(
    r'^(.+?)\s+CUSIP:\s*(\S+)\s+Symbol:\s*(\S+)',
    re.IGNORECASE
)
BROKER_A_TXN_RE = re.compile(
    r'^([\d,]+\.\d+)\s+'
    r'(' + DATE_RE + r')\s+'
    r'(' + DATE_RE + r')\s+'
    r'(' + MONEY_WITH_DOLLAR + r')\s+'
    r'(' + MONEY_WITH_DOLLAR + r')\s+'
    r'(' + MONEY_WITH_DOLLAR + r')\s+'
    r'(' + MONEY_WITH_DOLLAR + r')\s+'
    r'(' + MONEY_WITH_DOLLAR + r')\s+'
    r'(' + MONEY_WITH_DOLLAR + r')'
)
BROKER_A_SUBTOTAL_RE = re.compile(r'security subtotal', re.IGNORECASE)
BROKER_A_SKIP_RE = re.compile(
    r'(continued on next page|description|quantity|date acquired|'
    r'date sold|proceeds|cost or|accrued|wash sale|gain|federal|'
    r'form 1099|report on form|box \w|consider box|these transactions)',
    re.IGNORECASE
)


def parse_broker_a(lines: list[str]) -> list[Transaction]:
    transactions = []
    current_term = None
    current_desc = current_cusip = current_symbol = ""

    for line in lines:
        if SHORT_TERM_SECTION_RE.search(line):
            current_term = "short"; continue
        if LONG_TERM_SECTION_RE.search(line):
            current_term = "long"; continue
        if BROKER_A_SUBTOTAL_RE.search(line):
            continue
        if BROKER_A_SKIP_RE.search(line):
            continue

        header_line = re.sub(r'\s*\(Cont\.?\)\s*$', '', line, flags=re.IGNORECASE)
        hm = BROKER_A_HEADER_RE.match(header_line)
        if hm:
            current_desc, current_cusip, current_symbol = (
                hm.group(1).strip(), hm.group(2).strip(), hm.group(3).strip()
            )
            continue

        if current_term is None:
            continue

        m = BROKER_A_TXN_RE.match(line)
        if m:
            transactions.append(Transaction(
                description=current_desc,
                quantity=m.group(1),
                date_acquired=normalize_date(m.group(2)),
                date_sold=normalize_date(m.group(3)),
                proceeds=parse_money(m.group(4)),
                cost_basis=parse_money(m.group(5)),
                accrued_mkt_discount=parse_money(m.group(6)),
                wash_sale_disallowed=parse_money(m.group(7)),
                gain_loss=parse_money(m.group(8)),
                fed_tax_withheld=parse_money(m.group(9)),
                term=current_term,
                cusip=current_cusip,
                symbol=current_symbol,
            ))

    return transactions


# ---------------------------------------------------------------------------
# Broker B parser  (Fidelity format)
#   Security header:  Full Name, SYMBOL, CUSIP   (comma-separated)
#   Transaction row:  Sale  qty  MM/DD/YY  MM/DD/YY  proceeds  basis  [amd]  [wash]  gl  [tax]
#   Amounts have no $ sign; optional fields are simply absent
#   Separator lines are rows of dashes
# ---------------------------------------------------------------------------

BROKER_B_HEADER_RE = re.compile(
    r'^(.+),\s*([A-Z0-9&]+),\s*([A-Z0-9]{9,12})\s*$'  # CUSIP can contain letters
)
BROKER_B_DATE_ACQ = r'(?:' + DATE_RE + r'|various)'   # acquired date or "various"

BROKER_B_TXN_RE = re.compile(
    r'^Sale\s+'
    r'([\d,]+\.\d+)\s+'                   # quantity
    r'(' + BROKER_B_DATE_ACQ + r')\s+'    # date acquired (or "various")
    r'(' + DATE_RE + r')\s+'              # date sold
    r'(' + MONEY_NO_DOLLAR + r')\s+'      # proceeds
    r'(' + MONEY_NO_DOLLAR + r')'         # cost basis
    r'(?:\s+(' + MONEY_NO_DOLLAR + r'))?' # accrued mkt discount (optional)
    r'(?:\s+(' + MONEY_NO_DOLLAR + r'))?' # wash sale (optional)
    r'(?:\s+(' + MONEY_NO_DOLLAR + r'))?' # gain/loss (optional)
    r'(?:\s+(' + MONEY_NO_DOLLAR + r'))?' # fed tax withheld (optional)
)
BROKER_B_SUBTOTAL_RE = re.compile(r'^Subtotals\b', re.IGNORECASE)
BROKER_B_SEPARATOR_RE = re.compile(r'^[-\s]{10,}$')
BROKER_B_SKIP_RE = re.compile(
    r'(FORM 1099-B|Copy B|OMB No|IRS Form|1a Description|Action|Quantity|'
    r'Date Acquired|Date Sold|Proceeds|Cost or|Accrued|Wash Sale|Gain/Loss|'
    r'Federal Income|State|report on Form|basis is reported|reported as gross)',
    re.IGNORECASE
)


def parse_broker_b(lines: list[str]) -> list[Transaction]:
    transactions = []
    current_term = None
    current_desc = current_cusip = current_symbol = ""

    for line in lines:
        if SHORT_TERM_SECTION_RE.search(line):
            current_term = "short"; continue
        if LONG_TERM_SECTION_RE.search(line):
            current_term = "long"; continue
        if BROKER_B_SUBTOTAL_RE.match(line):
            continue
        if BROKER_B_SEPARATOR_RE.match(line):
            continue
        if BROKER_B_SKIP_RE.search(line):
            continue

        hm = BROKER_B_HEADER_RE.match(line)
        if hm:
            current_desc   = hm.group(1).strip()
            current_symbol = hm.group(2).strip()
            current_cusip  = hm.group(3).strip()
            continue

        if current_term is None:
            continue

        m = BROKER_B_TXN_RE.match(line)
        if m:
            # Fidelity omits zero-value optional fields entirely
            # Columns after basis: try to infer gain/loss as last numeric token
            # when intermediate fields are absent
            raw_amd  = m.group(6)
            raw_wash = m.group(7)
            raw_gl   = m.group(8)
            raw_tax  = m.group(9)

            # If only one optional field present it is gain/loss, not amd
            optionals = [x for x in [raw_amd, raw_wash, raw_gl, raw_tax] if x is not None]
            if len(optionals) == 1:
                amd, wash, gl, tax = 0.0, 0.0, parse_money(optionals[0]), 0.0
            elif len(optionals) == 2:
                amd, wash, gl, tax = 0.0, 0.0, parse_money(optionals[0]), parse_money(optionals[1])
            elif len(optionals) == 3:
                amd = parse_money(optionals[0])
                wash, gl, tax = 0.0, parse_money(optionals[1]), parse_money(optionals[2])
            elif len(optionals) == 4:
                amd  = parse_money(optionals[0])
                wash = parse_money(optionals[1])
                gl   = parse_money(optionals[2])
                tax  = parse_money(optionals[3])
            else:
                amd = wash = gl = tax = 0.0

            transactions.append(Transaction(
                description=current_desc,
                quantity=m.group(1),
                date_acquired=normalize_date(m.group(2)),
                date_sold=normalize_date(m.group(3)),
                proceeds=parse_money(m.group(4)),
                cost_basis=parse_money(m.group(5)),
                accrued_mkt_discount=amd,
                wash_sale_disallowed=wash,
                gain_loss=gl,
                fed_tax_withheld=tax,
                term=current_term,
                cusip=current_cusip,
                symbol=current_symbol,
            ))

    return transactions


# ---------------------------------------------------------------------------
# Broker auto-detection and dispatcher
# ---------------------------------------------------------------------------

def detect_broker(text: str) -> str:
    """Return 'fidelity', 'morgan_stanley', or raise if unrecognised."""
    if re.search(r'FIDELITY BROKERAGE SERVICES', text, re.IGNORECASE):
        return 'fidelity'
    if re.search(r'Morgan Stanley', text, re.IGNORECASE):
        return 'morgan_stanley'
    return None


def extract_transactions(pdf_path: str) -> list[Transaction]:
    all_lines = []
    full_text = []

    with pdfplumber.open(pdf_path) as pdf:
        for page in pdf.pages:
            text = page.extract_text(x_tolerance=3, y_tolerance=3)
            if text:
                full_text.append(text)
                all_lines.extend(line.strip() for line in text.splitlines())

    broker = detect_broker('\n'.join(full_text))
    if broker is None:
        print("ERROR: Unsupported PDF format. Only Morgan Stanley and Fidelity are currently supported.")
        sys.exit(1)
    print(f"Detected broker format: {broker}")

    if broker == 'fidelity':
        return parse_broker_b(all_lines)
    else:
        return parse_broker_a(all_lines)
# ---------------------------------------------------------------------------
# TXF generation
# ---------------------------------------------------------------------------

# TXF record identifiers
# H&R Block: 321 (short), 323 (long)
# TurboTax:  BD  (short), BE  (long)
RECORD_TYPE_HRB = {"short": "321", "long": "323"}
RECORD_TYPE_TT  = {"short": "BD",  "long": "BE"}


def format_txf_date(date_str: str) -> str:
    """Convert MM/DD/YYYY to TXF date format MM/DD/YYYY (already correct)."""
    return date_str


def group_transactions(transactions: list[Transaction]) -> list[Transaction]:
    """
    Group transactions by (symbol, term) where eligible:
      - No wash sales on any lot in the group (wash sale < $0.50 rounds to zero)
      - All lots share the same security and term (short or long)
      - Sale date does not need to match -- VAR-S or VAR-L covers all dates

    Eligible groups are collapsed into a single Transaction with:
      - date_acquired set to "VAR-S" (short-term) or "VAR-L" (long-term)
      - proceeds, cost_basis, and gain_loss summed

    Transactions with a wash sale >= $0.50 are left as individual records.
    Original PDF ordering is preserved: grouped records appear at the position
    of the first lot in the group.
    """
    from collections import defaultdict

    def has_wash_sale(t: Transaction) -> bool:
        return t.wash_sale_disallowed >= 0.50

    # Build buckets keyed by (symbol or description, term)
    # preserving first-seen position for ordering
    bucket_order: list[tuple] = []
    buckets: dict[tuple, list[Transaction]] = defaultdict(list)
    for t in transactions:
        key = (t.symbol or t.description, t.term)
        if key not in buckets:
            bucket_order.append(key)
        buckets[key].append(t)

    result = []
    for key in bucket_order:
        lots = buckets[key]
        term = lots[0].term

        # If any lot has a significant wash sale, keep all lots individual
        if any(has_wash_sale(t) for t in lots):
            result.extend(lots)
        elif len(lots) == 1:
            result.append(lots[0])
        else:
            var_date = "VAR-S" if term == "short" else "VAR-L"
            merged = Transaction(
                description=lots[0].description,
                quantity=f"{sum(float(t.quantity.replace(',', '')) for t in lots):.3f}",
                date_acquired=var_date,
                date_sold=lots[-1].date_sold,   # use last sale date as representative
                proceeds=sum(t.proceeds for t in lots),
                cost_basis=sum(t.cost_basis for t in lots),
                accrued_mkt_discount=sum(t.accrued_mkt_discount for t in lots),
                wash_sale_disallowed=0.0,
                gain_loss=sum(t.gain_loss for t in lots),
                fed_tax_withheld=sum(t.fed_tax_withheld for t in lots),
                term=term,
                cusip=lots[0].cusip,
                symbol=lots[0].symbol,
            )
            result.append(merged)

    return result


def build_txf_record(txn: Transaction, swap_amounts: bool, record_type: dict) -> list[str]:
    """Return the TXF lines for a single (or grouped) transaction."""
    rec = record_type[txn.term]

    desc = txn.symbol if txn.symbol else txn.description
    if txn.symbol and txn.description:
        desc = f"{txn.symbol} {txn.description}"
    desc = desc[:40].strip()

    adjusted_basis = txn.cost_basis + txn.wash_sale_disallowed

    def fmt(d: str) -> str:
        return d if d.startswith("VAR") else format_txf_date(d)

    first_amt  = adjusted_basis if swap_amounts else txn.proceeds
    second_amt = txn.proceeds   if swap_amounts else adjusted_basis

    return [
        "TD",
        f"N{rec}",
        "C1",
        "L1",
        f"P{desc}",
        f"D{fmt(txn.date_acquired)}",
        f"D{fmt(txn.date_sold)}",
        f"${first_amt:.2f}",
        f"${second_amt:.2f}",
        f"${txn.wash_sale_disallowed:.2f}" if txn.wash_sale_disallowed != 0 else "$",
        "^",
    ]


def transactions_to_txf(transactions: list[Transaction], tax_year: int = None,
                        swap_amounts: bool = False, turbotax: bool = False) -> str:
    """
    Build a TXF file for H&R Block (default) or TurboTax (--tt flag).
    Eligible transactions are grouped using VAR-S / VAR-L date labels.
    """
    if tax_year is None:
        tax_year = datetime.date.today().year - 1

    record_type = RECORD_TYPE_TT if turbotax else RECORD_TYPE_HRB
    output_txns = group_transactions(transactions)

    lines = []
    lines.append("V042")
    lines.append("AConsolidated 1099-B")
    lines.append(f"D{datetime.date.today().strftime('%m/%d/%Y')}")
    lines.append(f"T{tax_year}")
    lines.append("^")

    for txn in output_txns:
        lines.extend(build_txf_record(txn, swap_amounts, record_type))

    return "\r\n".join(lines) + "\r\n"
# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    if len(sys.argv) < 2:
        print("Usage: python 1099b_to_txf.py <input.pdf> [output.txf] [--tt] [--swap|--no-swap]")
        print("  --tt       Format for TurboTax (default: H&R Block)")
        print("  --swap     Force proceeds/basis swap (default: on for H&R Block, off for TurboTax)")
        print("  --no-swap  Disable proceeds/basis swap")
        sys.exit(1)

    pdf_path = sys.argv[1]
    txf_path = sys.argv[2] if len(sys.argv) > 2 else pdf_path.rsplit('.', 1)[0] + ".txf"

    print(f"Reading PDF: {pdf_path}")
    transactions = extract_transactions(pdf_path)

    if not transactions:
        print("WARNING: No transactions found. Check that the PDF contains a "
              "'Short-Term Covered' or 'Long-Term Covered' section.")
        sys.exit(1)

    short_count = sum(1 for t in transactions if t.term == "short")
    long_count  = sum(1 for t in transactions if t.term == "long")
    print(f"Found {len(transactions)} transactions  "
          f"({short_count} short-term, {long_count} long-term)")

    # Group transactions and show what will actually go into the TXF
    grouped_txns = group_transactions(transactions)
    grouped_count = len(transactions) - len(grouped_txns)
    if grouped_count > 0:
        print(f"Grouped into {len(grouped_txns)} TXF records "
              f"({grouped_count} transactions consolidated using VAR-S/VAR-L)")

    # Print a preview table of what will be written to TXF
    print(f"\n{'#':<4} {'Symbol':<10} {'Acquired':<12} {'Sold':<12} "
          f"{'Proceeds':>10} {'Basis':>10} {'Wash':>8} {'G/L':>10} {'Term':<6}")
    print("-" * 89)
    for i, t in enumerate(grouped_txns, 1):
        sym = (t.symbol or t.description[:8])
        print(f"{i:<4} {sym:<10} {t.date_acquired:<12} {t.date_sold:<12} "
              f"{t.proceeds:>10.2f} {t.cost_basis:>10.2f} "
              f"{t.wash_sale_disallowed:>8.2f} {t.gain_loss:>10.2f} {t.term:<6}")

    short_txns = [t for t in grouped_txns if t.term == "short"]
    long_txns  = [t for t in grouped_txns if t.term == "long"]

    def subtotal(txns):
        return sum(t.proceeds for t in txns), sum(t.cost_basis for t in txns), sum(t.gain_loss for t in txns)

    sp, sb, sg = subtotal(short_txns)
    lp, lb, lg = subtotal(long_txns)
    tp, tb, tg = sp + lp, sb + lb, sg + lg

    sw, lw, tw = (sum(t.wash_sale_disallowed for t in short_txns),
                  sum(t.wash_sale_disallowed for t in long_txns),
                  sum(t.wash_sale_disallowed for t in grouped_txns))
    print("-" * 89)
    if short_txns:
        print(f"{'S-TERM':<4} {'':<8} {'':<12} {'':<12} {sp:>10.2f} {sb:>10.2f} {sw:>8.2f} {sg:>10.2f}")
    if long_txns:
        print(f"{'L-TERM':<4} {'':<8} {'':<12} {'':<12} {lp:>10.2f} {lb:>10.2f} {lw:>8.2f} {lg:>10.2f}")
    print("-" * 89)
    print(f"{'TOTAL':<4} {'':<9} {'':<12} {'':<12} {tp:>10.2f} {tb:>10.2f} {tw:>8.2f} {tg:>10.2f}")

    turbotax = "--tt" in sys.argv
    # --swap is required for H&R Block; not needed for TurboTax
    swap = "--swap" in sys.argv or (not turbotax and "--swap" not in sys.argv and not turbotax)
    # Default: swap on for H&R Block, off for TurboTax
    swap = ("--tt" not in sys.argv) and ("--no-swap" not in sys.argv)

    txf_content = transactions_to_txf(transactions, swap_amounts=swap, turbotax=turbotax)
    if turbotax:
        print("NOTE: TXF output formatted for TurboTax (record codes BD/BE, proceeds first)")
    elif swap:
        print("NOTE: TXF output formatted for H&R Block (record codes 321/323, cost basis first)")

    with open(txf_path, "w") as f:
        f.write(txf_content)

    print(f"\nTXF file written to: {txf_path}")
    print("\nTo import in H&R Block:")
    print("  1. From the menu choose File -> Import Financial Information")
    print("  2. Select the generated .txf file")


if __name__ == "__main__":
    main()
