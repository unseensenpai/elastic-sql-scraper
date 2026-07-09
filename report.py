"""
report.py
=========
Turns the analysis JSON produced by scraper.py into a readable markdown file
plus a console summary.

The report has four sections:
  1. Priority     -- by total waste: "what do I fix to gain the most"
  2. Inefficiency -- by waste ratio: "which endpoint is the most wasteful"
  3. Evidence     -- SQL template dump of the worst transaction
  4. Truncated    -- endpoints hitting the APM span cap; their real N+1 is worse

Usage:
  python report.py                  # every *_apm_report.json in the folder
  python report.py report.json ...  # specific files
"""

import glob
import json
import os
import sys

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

REPORT_GLOB = "*_apm_report.json"
TOP_N = 20
EVIDENCE_N = 10

# Minimum per-transaction repeats required to enter the inefficiency table.
# Anything below this is statistical noise.
MIN_REPEAT_FOR_INEFFICIENCY = 3


def clip(text, n):
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 3] + "..."


def load(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def priority_rows(endpoints):
    """Endpoints with waste, ranked by total gain potential."""
    rows = [e for e in endpoints if e["total_waste_ms"] > 0]
    rows.sort(key=lambda e: e["total_waste_ms"], reverse=True)
    return rows[:TOP_N]


def inefficiency_rows(endpoints):
    """Endpoints spending most of their time on repeated queries."""
    rows = [
        e
        for e in endpoints
        if e["median_repeat"] >= MIN_REPEAT_FOR_INEFFICIENCY and e["waste_pct"] > 0
    ]
    rows.sort(key=lambda e: e["waste_pct"], reverse=True)
    return rows[:TOP_N]


def evidence_rows(endpoints):
    """
    Endpoints worth showing evidence for. Ranked by inefficiency, NOT by total
    waste: a heavily-called but healthy endpoint (waste%=0) should not take up
    room here. Evidence exists to say "there really is an N+1 in this one".
    """
    rows = [
        e
        for e in endpoints
        if e["median_repeat"] >= MIN_REPEAT_FOR_INEFFICIENCY and e["waste_pct"] > 0
    ]
    rows.sort(key=lambda e: (e["waste_pct"], e["total_waste_ms"]), reverse=True)
    return rows[:EVIDENCE_N]


def truncated_rows(endpoints):
    rows = [e for e in endpoints if e["truncated_calls"] > 0]
    rows.sort(key=lambda e: e["truncated_calls"], reverse=True)
    return rows


# ---------------------------------------------------------------------------
# Konsol
# ---------------------------------------------------------------------------
def print_console(data, path):
    line = "=" * 78
    meta = data.get("meta", {})
    print(f"\n{line}")
    print(f" {meta.get('service', os.path.basename(path))}")
    print(
        f" {data['total_spans']:,} SQL spans | "
        f"{data['total_transactions']:,} transactions | "
        f"{data['total_sql_ms']:,.0f} ms total SQL"
    )
    if data.get("observed_span_cap"):
        print(f" [!] APM span cap: {data['observed_span_cap']} (truncated tx present)")
    print(line)

    print(f"\n[1] PRIORITY - total waste (Top {TOP_N})")
    print(
        f"  {'waste(ms)':>10} | {'calls':>6} | {'repeat':>13} | "
        f"{'waste%':>6} | endpoint"
    )
    rows = priority_rows(data["endpoints"])
    if not rows:
        print("    (no waste detected)")
    for e in rows:
        rep = f"{e['median_repeat']}/{e['max_repeat']}"
        flag = " [truncated]" if e["truncated_calls"] else ""
        print(
            f"  {e['total_waste_ms']:10,.0f} | {e['calls']:6,} | {rep:>13} | "
            f"{e['waste_pct']:5.0f}% | {clip(e['endpoint'], 44)}{flag}"
        )

    print(
        f"\n[2] INEFFICIENCY - share of duration wasted "
        f"(repeat >= {MIN_REPEAT_FOR_INEFFICIENCY})"
    )
    print(
        f"  {'waste%':>6} | {'med waste':>10} | {'med dur':>9} | "
        f"{'calls':>6} | {'repeat':>13} | endpoint"
    )
    rows = inefficiency_rows(data["endpoints"])
    if not rows:
        print("    (no entries)")
    for e in rows:
        rep = f"{e['median_repeat']}/{e['max_repeat']}"
        print(
            f"  {e['waste_pct']:5.0f}% | {e['median_waste_ms']:9.0f}ms | "
            f"{e['median_duration_ms']:8.0f}ms | {e['calls']:6,} | {rep:>13} | "
            f"{clip(e['endpoint'], 40)}"
        )

    print(f"\n[3] EVIDENCE - SQL dump of the worst transaction (Top {EVIDENCE_N})")
    rows = evidence_rows(data["endpoints"])
    if not rows:
        print("    (no endpoint needs evidence)")
    for e in rows:
        if not e["worst_templates"]:
            continue
        print(f"\n  {e['endpoint']}  ({e['waste_pct']:.0f}% waste)")
        print(
            f"    tx={e['worst_transaction_id']}  trace={e['worst_trace_id']}"
            f"  (max {e['max_repeat']} repeats)"
        )
        for t in e["worst_templates"]:
            if t["count"] < 2:
                continue
            tag = " [single-param IN]" if t["single_param_in"] else ""
            print(
                f"    {t['count']:5}x  {t['median_ms']:6.2f}ms/query"
                f"  ={t['total_ms']:8.0f}ms{tag}"
            )
            print(f"           {clip(t['sql'], 100)}")

    trunc = truncated_rows(data["endpoints"])
    if trunc:
        print(f"\n[4] TRUNCATED - hit the APM span cap ({data['observed_span_cap']})")
        print("    The real N+1 in these endpoints is WORSE than reported.")
        for e in trunc:
            print(
                f"  {e['truncated_calls']:4}/{e['calls']} calls truncated | "
                f"{clip(e['endpoint'], 55)}"
            )


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------
def row(cells):
    return "| " + " | ".join(str(c) for c in cells) + " |"


def write_markdown(data, path, out_path):
    meta = data.get("meta", {})
    md = []

    md.append(f"# APM N+1 Analysis — {meta.get('service', os.path.basename(path))}\n")
    md.append(f"- **Generated:** {meta.get('generated_at', '?')}")
    md.append(f"- **SQL spans:** {data['total_spans']:,}")
    md.append(f"- **Transactions:** {data['total_transactions']:,}")
    md.append(f"- **Total SQL time:** {data['total_sql_ms']:,.0f} ms")
    if data.get("observed_span_cap"):
        md.append(
            f"- **APM span cap:** {data['observed_span_cap']} "
            "— transactions hitting the cap have a worse real N+1"
        )
    if data.get("orphan_transactions"):
        md.append(
            f"- **Span groups with no transaction document:** "
            f"{data['orphan_transactions']:,}"
        )

    md.append("\n> **waste(ms)** = time lost to repeated queries.")
    md.append("> One query is legitimate; `(repeat − 1) × median_duration` is waste.")
    md.append("> The **repeat** column is `median/max` — repeats within a single transaction.\n")

    md.append(f"\n## 1) Priority — Total Waste (Top {TOP_N})\n")
    md.append("What to fix for the largest gain.\n")
    md.append(row(["Total waste (ms)", "Calls", "Repeat (med/max)", "Waste %", "Endpoint"]))
    md.append(row(["---:", "---:", "---:", "---:", "---"]))
    for e in priority_rows(data["endpoints"]):
        flag = " ⚠️" if e["truncated_calls"] else ""
        md.append(
            row(
                [
                    f"{e['total_waste_ms']:,.0f}",
                    f"{e['calls']:,}",
                    f"{e['median_repeat']}/{e['max_repeat']}",
                    f"{e['waste_pct']:.0f}%",
                    f"`{clip(e['endpoint'], 60)}`{flag}",
                ]
            )
        )

    md.append(f"\n## 2) Inefficiency — Waste Ratio (repeat ≥ {MIN_REPEAT_FOR_INEFFICIENCY})\n")
    md.append("Endpoints spending most of their time on repeated queries.\n")
    md.append(
        row(["Waste %", "Med. waste (ms)", "Med. duration (ms)", "Calls", "Repeat", "Endpoint"])
    )
    md.append(row(["---:", "---:", "---:", "---:", "---:", "---"]))
    for e in inefficiency_rows(data["endpoints"]):
        md.append(
            row(
                [
                    f"{e['waste_pct']:.0f}%",
                    f"{e['median_waste_ms']:.0f}",
                    f"{e['median_duration_ms']:.0f}",
                    f"{e['calls']:,}",
                    f"{e['median_repeat']}/{e['max_repeat']}",
                    f"`{clip(e['endpoint'], 55)}`",
                ]
            )
        )

    md.append("\n## 3) Evidence — SQL Dump of the Worst Transaction\n")
    md.append(
        "Ranked by inefficiency. Heavily-called but waste-free endpoints do not "
        "appear here.\n"
    )
    for e in evidence_rows(data["endpoints"]):
        if not e["worst_templates"]:
            continue
        md.append(f"\n### `{e['endpoint']}` — {e['waste_pct']:.0f}% waste\n")
        md.append(
            f"Worst call: `{e['max_repeat']}` repeats · "
            f"trace `{e['worst_trace_id']}` · tx `{e['worst_transaction_id']}`\n"
        )
        md.append(row(["Repeat", "Median (ms)", "Total (ms)", "SQL template"]))
        md.append(row(["---:", "---:", "---:", "---"]))
        for t in e["worst_templates"]:
            if t["count"] < 2:
                continue
            tag = " `IN(@p?)`" if t["single_param_in"] else ""
            md.append(
                row(
                    [
                        t["count"],
                        f"{t['median_ms']:.2f}",
                        f"{t['total_ms']:.0f}",
                        f"{clip(t['sql'], 95)}{tag}",
                    ]
                )
            )

    trunc = truncated_rows(data["endpoints"])
    if trunc:
        md.append(f"\n## 4) Truncated Transactions (span cap = {data['observed_span_cap']})\n")
        md.append("The APM agent capped the span count. **Real N+1 is worse than reported.**\n")
        md.append(row(["Truncated / Total calls", "Endpoint"]))
        md.append(row(["---:", "---"]))
        for e in trunc:
            md.append(row([f"{e['truncated_calls']} / {e['calls']}", f"`{e['endpoint']}`"]))

    with open(out_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    print(f"\n  -> Markdown written: {out_path}")


def main():
    files = sys.argv[1:] or sorted(glob.glob(REPORT_GLOB))
    if not files:
        print(f"No reports found (pattern: {REPORT_GLOB}).")
        print("Run first: python scraper.py")
        return

    for path in files:
        if not os.path.exists(path):
            print(f"[SKIPPED] File not found: {path}")
            continue
        try:
            data = load(path)
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[ERROR] cannot read {path}: {exc}")
            continue

        if "endpoints" not in data:
            print(f"[SKIPPED] {path} is in the old format. Re-scrape: python scraper.py")
            continue

        print_console(data, path)
        base = os.path.splitext(os.path.basename(path))[0]
        out_dir = os.path.dirname(os.path.abspath(path))
        write_markdown(data, path, os.path.join(out_dir, f"{base}_summary.md"))


if __name__ == "__main__":
    main()
