"""
backfill.py
===========
Runs OLD-format reports (the ~300 MB ones containing `raw_sql_spans`) through
the new analyzer and rewrites them in the new format. Never touches Elastic.

Purpose: re-evaluate past scrapes with the new N+1 metrics and watch the trend.
The new format is ~400 KB (726x smaller).

Usage:
  python backfill.py oldresults/*.json
  python report.py oldresults/*_v2.json

Note: old reports did not store `trace.id`, so the evidence section shows an
empty trace link. Fresh scrapes fill it in.

Requires: pip install ijson   (streaming read, to avoid loading 300 MB at once)
"""

import json
import os
import sys
from datetime import datetime

from analyzer import NPlusOneAnalyzer

try:
    import ijson
except ImportError:
    raise SystemExit("This tool requires `ijson`:  pip install ijson")

SUFFIX = "_v2.json"


def backfill(src_path, min_calls=2):
    analyzer = NPlusOneAnalyzer(min_calls=min_calls)

    # The old report copied transaction duration onto EVERY span; read it once per tx.
    tx_meta = {}

    with open(src_path, "rb") as f:
        for span in ijson.items(f, "raw_sql_spans.item"):
            tx_id = span.get("transaction_id")
            if not tx_id:
                continue
            analyzer.add_span(
                transaction_id=tx_id,
                trace_id=None,  # old format did not store trace.id
                sql=span.get("sql_statement"),
                duration_ms=float(span.get("sql_duration_ms") or 0),
            )
            if tx_id not in tx_meta:
                tx_meta[tx_id] = (
                    span.get("endpoint") or "Unknown",
                    float(span.get("endpoint_total_duration_ms") or 0),
                )

    for tx_id, (endpoint, duration_ms) in tx_meta.items():
        analyzer.add_transaction(tx_id, endpoint, duration_ms)

    return analyzer.finalize()


def main():
    paths = sys.argv[1:]
    if not paths:
        print("Usage: python backfill.py <old_report.json> [...]")
        return

    for src in paths:
        if not os.path.exists(src):
            print(f"[SKIPPED] File not found: {src}")
            continue
        if src.endswith(SUFFIX):
            continue

        print(f"-> {os.path.basename(src)}")
        try:
            result = backfill(src)
        except (ijson.JSONError, OSError) as exc:
            print(f"   [ERROR] {exc}")
            continue

        if not result.total_spans:
            print("   [SKIPPED] raw_sql_spans empty, or not the old format.")
            continue

        service = os.path.basename(src).split("_")[0]
        dst = src[: -len(".json")] + SUFFIX
        payload = {
            "meta": {
                "generated_at": datetime.now().isoformat(timespec="seconds"),
                "service": service,
                "source": os.path.basename(src),
                "note": "backfilled from an old report (no trace.id)",
            },
            **result.to_dict(),
        }
        with open(dst, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)

        src_mb = os.path.getsize(src) / 1024 / 1024
        dst_kb = os.path.getsize(dst) / 1024
        print(
            f"   {result.total_spans:,} spans | {result.total_transactions:,} tx | "
            f"{len(result.endpoints)} endpoints | cap={result.observed_span_cap or '-'}"
        )
        print(f"   {src_mb:,.0f} MB -> {dst_kb:,.0f} KB   {dst}")


if __name__ == "__main__":
    main()
