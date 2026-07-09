"""
scraper.py
==========
Pulls spans/transactions from Elastic APM and runs the N+1 analysis AS A STREAM.

Important: raw spans are NEVER written to disk. Their only use is counting
within-transaction repeats, and that happens while scraping. The report is
therefore ~1 MB instead of 280 MB.

Output: <service>_<date>_apm_report.json  (analysis result, not raw data)
To render it: python report.py
"""

import glob
import json
import os
import shutil
from datetime import datetime, timedelta

import requests

from analyzer import NPlusOneAnalyzer

CONFIG_PATH = "config.json"
ARCHIVE_DIR = "oldresults"
SCROLL_TIME = "2m"
INDEX_PATTERN = "apm-7.17.1-*"

# Fields fetched from Elastic. Minimal, since raw spans never hit disk.
SOURCE_FIELDS = [
    "processor.event",
    "transaction.id",
    "transaction.name",
    "transaction.duration.us",
    "trace.id",
    "span.db.statement",
    "span.duration.us",
]


def load_config():
    if not os.path.exists(CONFIG_PATH):
        raise SystemExit(f"Error: {CONFIG_PATH} not found!")
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def build_time_filter(config):
    """
    Build the Elastic @timestamp range filter. Returns None for no filter.

    Timezone: APM stores @timestamp in UTC. astimezone() emits an ISO string
    carrying the local offset ("...+03:00"), which Elastic converts correctly.
    When writing start_time by hand, include an offset or use UTC ("...Z").
    """
    start_time = config.get("start_time")
    if start_time:
        print(f"[Time] after start_time: {start_time}")
        return {"range": {"@timestamp": {"gte": start_time}}}

    minutes = config.get("lookback_minutes", 1440)
    if minutes:
        gte = (datetime.now().astimezone() - timedelta(minutes=minutes)).isoformat()
        print(f"[Time] last {minutes} min (>= {gte})")
        return {"range": {"@timestamp": {"gte": gte}}}

    print("[Time] no filter - scanning all data.")
    return None


def archive_previous_reports():
    """Move older reports aside so only the latest snapshot sits in the root."""
    os.makedirs(ARCHIVE_DIR, exist_ok=True)
    moved = 0
    for pattern in ("*_apm_report.json", "*_apm_report_summary.md"):
        for src in glob.glob(pattern):
            dst = os.path.join(ARCHIVE_DIR, os.path.basename(src))
            if os.path.exists(dst):
                os.remove(dst)
            shutil.move(src, dst)
            moved += 1
    print(
        f"[Archive] moved {moved} old file(s) into '{ARCHIVE_DIR}/'."
        if moved
        else "[Archive] no old reports to move."
    )


def iter_hits(es_url, service_name, batch_size, time_filter, max_docs=None):
    """
    Yield documents one by one via the scroll API. Nothing is accumulated.

    With max_docs=None the whole window is scanned (recommended). Since raw
    spans never hit disk, keeping a ceiling costs nothing to remove, while
    dropping it directly removes sampling bias.
    """
    must = [{"term": {"service.name": service_name}}]
    if time_filter:
        must.append(time_filter)

    query = {
        "size": batch_size,
        "_source": SOURCE_FIELDS,
        "query": {
            "bool": {
                "must": must,
                "should": [
                    {"term": {"processor.event": "transaction"}},
                    {"term": {"processor.event": "span"}},
                ],
                "minimum_should_match": 1,
            }
        },
        # No sort -> Elastic uses _doc order, the fastest path. We scan the
        # whole window anyway, so order does not matter.
    }

    scroll_id = None
    seen = 0
    try:
        response = requests.post(
            f"{es_url}/{INDEX_PATTERN}/_search?scroll={SCROLL_TIME}", json=query
        )
        if response.status_code != 200:
            print(f"Elastic error: {response.text[:400]}")
            return

        while True:
            payload = response.json()
            # Re-read scroll_id every round: Elastic may rotate it, and reusing
            # a stale id silently replays the same page.
            scroll_id = payload.get("_scroll_id")
            hits = payload.get("hits", {}).get("hits", [])
            if not hits:
                break

            for hit in hits:
                yield hit.get("_source", {})
            seen += len(hits)
            print(f"  -> {seen:,} documents processed", end="\r", flush=True)

            if max_docs and seen >= max_docs:
                print(f"\n  -> reached max_docs limit ({max_docs:,}).")
                break

            response = requests.post(
                f"{es_url}/_search/scroll",
                json={"scroll": SCROLL_TIME, "scroll_id": scroll_id},
            )
            if response.status_code != 200:
                print("\n  -> scroll connection lost.")
                break

        print(f"\n  -> Scrape complete: {seen:,} documents.")
    finally:
        # Release the scroll context so it does not linger on the cluster.
        if scroll_id:
            try:
                requests.delete(f"{es_url}/_search/scroll", json={"scroll_id": [scroll_id]})
            except requests.RequestException:
                pass


def analyze_service(es_url, service_name, config):
    analyzer = NPlusOneAnalyzer(min_calls=config.get("min_calls", 2))
    time_filter = build_time_filter(config)

    hits = iter_hits(
        es_url,
        service_name,
        config.get("batch_size", 10000),
        time_filter,
        config.get("max_docs"),
    )

    for source in hits:
        event = source.get("processor", {}).get("event")
        transaction = source.get("transaction", {})
        tx_id = transaction.get("id")

        if event == "transaction":
            analyzer.add_transaction(
                transaction_id=tx_id,
                endpoint=transaction.get("name", "Unknown"),
                duration_ms=transaction.get("duration", {}).get("us", 0) / 1000.0,
            )

        elif event == "span":
            span = source.get("span", {})
            sql = span.get("db", {}).get("statement")
            if sql:
                analyzer.add_span(
                    transaction_id=tx_id,
                    trace_id=source.get("trace", {}).get("id"),
                    sql=sql,
                    duration_ms=span.get("duration", {}).get("us", 0) / 1000.0,
                )

    return analyzer.finalize()


def write_report(result, service_name):
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M")
    file_name = f"{service_name}_{timestamp}_apm_report.json"

    payload = {
        "meta": {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "service": service_name,
        },
        **result.to_dict(),
    }
    with open(file_name, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    size_kb = os.path.getsize(file_name) / 1024
    print(f"[OK] Report written: {file_name} ({size_kb:,.0f} KB)")
    return file_name


def main():
    config = load_config()
    es_url = config["elastic_url"]
    services = config["target_services"]

    archive_previous_reports()
    print(f"\nProcessing {len(services)} service(s).")

    for service_name in services:
        print(f"\n{'=' * 60}\nPROCESSING: {service_name}\n{'=' * 60}")
        result = analyze_service(es_url, service_name, config)

        if not result.total_spans:
            print(f"[{service_name}] no SQL spans found, no report generated.")
            continue

        print(
            f"  {result.total_spans:,} SQL spans | "
            f"{result.total_transactions:,} transactions | "
            f"{len(result.endpoints)} endpoints"
        )
        if result.observed_span_cap:
            print(
                f"  [!] APM span cap detected: {result.observed_span_cap}"
                " (those transactions are truncated; real N+1 is worse)"
            )
        write_report(result, service_name)

    print("\nFor a readable summary: python report.py")


if __name__ == "__main__":
    main()
