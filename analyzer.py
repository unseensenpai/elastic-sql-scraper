"""
analyzer.py
===========
Detects real N+1 query problems from APM spans.

Core rule: N+1 means the same SQL template repeats WITHIN A SINGLE TRANSACTION.
The same query repeating across different transactions is normal -- it only
means that endpoint was called many times.

Tools that miss this distinction report a healthy endpoint called 1500 times as
"repeat_count=1500, N+1!".

This module does NOT depend on Elastic; it is made of pure functions and is
tested with synthetic spans. Usage:

    a = NPlusOneAnalyzer()
    for span in spans:
        a.add_span(tx_id, trace_id, sql, duration_ms)
    for tx in transactions:
        a.add_transaction(tx_id, endpoint, duration_ms)
    result = a.finalize()
"""

from __future__ import annotations

import re
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------------------
# SQL normalization
# ---------------------------------------------------------------------------
# Parameter lists such as `in (@p0,@p1,@p2)` are collapsed first; any remaining
# single `@pN` becomes `@p?`. Otherwise the same query lands in different groups
# depending on its parameter count, which breaks repeat counting.
#
# These patterns assume .NET-style parameters (@p0, @p1). Other agents use `?`
# (JDBC), `$1` (node-pg) or `%s` (psycopg2). Repeat counting and waste_ms still
# work there -- only the single-param IN flag stays silent. See README.
_IN_PARAMS_RE = re.compile(r"@p\d+(\s*,\s*@p\d+)*")
_SINGLE_PARAM_RE = re.compile(r"@p\d+")
_WS_RE = re.compile(r"\s+")

# `... in (@p0)` -- signature of a single-object lazy load (XPO/EF).
_SINGLE_IN_RE = re.compile(r"\bin\s*\(\s*@p\d+\s*\)", re.IGNORECASE)

# How many templates to show per endpoint in the evidence section
EVIDENCE_TEMPLATE_LIMIT = 8
# Where evidence SQL templates get truncated
EVIDENCE_SQL_LEN = 160


def normalize_sql(sql: Optional[str]) -> str:
    """Collapse parameters and whitespace into a comparable template."""
    if not sql:
        return ""
    s = _IN_PARAMS_RE.sub("@p?", sql)
    s = _SINGLE_PARAM_RE.sub("@p?", s)
    return _WS_RE.sub(" ", s).strip()


def has_single_param_in(sql: Optional[str]) -> bool:
    """
    `in (@p0)` -- a single-parameter IN, the classic N+1 signature.

    Must be read from the ORIGINAL sql: normalize_sql collapses single- and
    multi-parameter IN into the same template, erasing this distinction.
    """
    if not sql:
        return False
    return bool(_SINGLE_IN_RE.search(sql))


def _percentile(values: list[int], pct: float) -> int:
    """Nearest-rank percentile. statistics.quantiles fails on small samples."""
    if not values:
        return 0
    ordered = sorted(values)
    k = max(1, min(len(ordered), round(pct / 100.0 * len(ordered))))
    return ordered[k - 1]


# ---------------------------------------------------------------------------
# Sonuc yapilari
# ---------------------------------------------------------------------------
@dataclass
class EndpointStats:
    endpoint: str

    calls: int = 0
    total_sql_count: int = 0
    total_sql_ms: float = 0.0

    median_repeat: int = 0
    p95_repeat: int = 0
    max_repeat: int = 0

    median_waste_ms: float = 0.0
    total_waste_ms: float = 0.0
    median_duration_ms: float = 0.0
    waste_pct: float = 0.0

    truncated_calls: int = 0

    worst_transaction_id: Optional[str] = None
    worst_trace_id: Optional[str] = None
    worst_templates: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "endpoint": self.endpoint,
            "calls": self.calls,
            "total_sql_count": self.total_sql_count,
            "total_sql_ms": round(self.total_sql_ms, 1),
            "median_repeat": self.median_repeat,
            "p95_repeat": self.p95_repeat,
            "max_repeat": self.max_repeat,
            "median_waste_ms": round(self.median_waste_ms, 1),
            "total_waste_ms": round(self.total_waste_ms, 1),
            "median_duration_ms": round(self.median_duration_ms, 1),
            "waste_pct": round(self.waste_pct, 1),
            "truncated_calls": self.truncated_calls,
            "worst_transaction_id": self.worst_transaction_id,
            "worst_trace_id": self.worst_trace_id,
            "worst_templates": self.worst_templates,
        }


@dataclass
class AnalysisResult:
    endpoints: list[EndpointStats]
    total_spans: int
    total_transactions: int
    total_sql_ms: float
    observed_span_cap: int
    orphan_transactions: int

    def to_dict(self) -> dict:
        return {
            "total_spans": self.total_spans,
            "total_transactions": self.total_transactions,
            "total_sql_ms": round(self.total_sql_ms, 1),
            "observed_span_cap": self.observed_span_cap,
            "orphan_transactions": self.orphan_transactions,
            "endpoints": [e.to_dict() for e in self.endpoints],
        }


# ---------------------------------------------------------------------------
# Analiz
# ---------------------------------------------------------------------------
class NPlusOneAnalyzer:
    """
    Consumes spans as a stream; never accumulates raw SQL text.

    The only thing held in memory is a per-transaction
    `template -> [duration, ...]` mapping. Verified on 426k spans /
    19.7k transactions.
    """

    UNKNOWN_ENDPOINT = "<no-transaction-document>"

    def __init__(self, min_calls: int = 2):
        self.min_calls = min_calls
        # tx_id -> {template: [duration_ms, ...]}
        self._tx_templates: dict[str, dict[str, list[float]]] = defaultdict(
            lambda: defaultdict(list)
        )
        # tx_id -> templates seen with a single-param IN
        self._tx_single_in: dict[str, set[str]] = defaultdict(set)
        self._tx_trace: dict[str, str] = {}
        # tx_id -> (endpoint, duration_ms)
        self._tx_meta: dict[str, tuple[str, float]] = {}

        self.total_spans = 0
        self.total_sql_ms = 0.0

    # -- ingestion ----------------------------------------------------------
    def add_span(
        self,
        transaction_id: Optional[str],
        trace_id: Optional[str],
        sql: Optional[str],
        duration_ms: float,
    ) -> None:
        """Add a SQL span. Spans without SQL are ignored."""
        template = normalize_sql(sql)
        if not template or not transaction_id:
            return

        self.total_spans += 1
        self.total_sql_ms += duration_ms

        self._tx_templates[transaction_id][template].append(duration_ms)
        if has_single_param_in(sql):
            self._tx_single_in[transaction_id].add(template)
        if trace_id:
            self._tx_trace.setdefault(transaction_id, trace_id)

    def add_transaction(
        self, transaction_id: str, endpoint: str, duration_ms: float
    ) -> None:
        self._tx_meta[transaction_id] = (endpoint, duration_ms)

    # -- computation --------------------------------------------------------
    def _transaction_waste(self, templates: dict[str, list[float]]) -> tuple[float, int]:
        """
        Time lost to repeats in this transaction, plus the repeat count of its
        most-repeated template.

        One query is legitimate; the rest is waste -> (n - 1) * median(duration).
        Median is used so a single slow outlier cannot inflate the total.
        """
        waste = 0.0
        max_repeat = 0
        for durations in templates.values():
            n = len(durations)
            if n > max_repeat:
                max_repeat = n
            if n > 1:
                waste += (n - 1) * statistics.median(durations)
        return waste, max_repeat

    @staticmethod
    def _detect_span_cap(span_counts: dict[str, int]) -> int:
        """
        APM agents cap spans per transaction (transaction_max_spans, default
        500). Rather than hardcoding it, infer the cap from the data.

        A cap's signature: MORE THAN ONE transaction stops at exactly the same
        span count. Natural distributions do not pile up like that. A single
        transaction being the largest is not a cap -- it is just the largest.

        Real data (426k spans): 15 transactions at 500, one each at 492/455/452.
        So 500 is the cap.
        """
        if not span_counts:
            return 0
        max_count = max(span_counts.values())
        at_max = sum(1 for c in span_counts.values() if c == max_count)
        return max_count if at_max > 1 else 0

    def _build_evidence(self, tx_id: str) -> list[dict]:
        templates = self._tx_templates[tx_id]
        single_in = self._tx_single_in.get(tx_id, set())
        ranked = sorted(templates.items(), key=lambda kv: len(kv[1]), reverse=True)

        evidence = []
        for template, durations in ranked[:EVIDENCE_TEMPLATE_LIMIT]:
            evidence.append(
                {
                    "count": len(durations),
                    "median_ms": round(statistics.median(durations), 2),
                    "total_ms": round(sum(durations), 1),
                    "single_param_in": template in single_in,
                    "sql": template[:EVIDENCE_SQL_LEN],
                }
            )
        return evidence

    def finalize(self) -> AnalysisResult:
        span_counts = {
            tx: sum(len(d) for d in tmpl.values())
            for tx, tmpl in self._tx_templates.items()
        }
        observed_cap = self._detect_span_cap(span_counts)

        orphan = 0
        # endpoint -> accumulated per-call measurements
        buckets: dict[str, dict] = defaultdict(
            lambda: {
                "repeats": [],
                "wastes": [],
                "durations": [],
                "sql_count": 0,
                "sql_ms": 0.0,
                "truncated": 0,
                "worst_repeat": -1,
                "worst_tx": None,
            }
        )

        for tx_id, templates in self._tx_templates.items():
            meta = self._tx_meta.get(tx_id)
            if meta is None:
                orphan += 1
                endpoint, tx_duration = self.UNKNOWN_ENDPOINT, 0.0
            else:
                endpoint, tx_duration = meta

            waste, max_repeat = self._transaction_waste(templates)
            b = buckets[endpoint]
            b["repeats"].append(max_repeat)
            b["wastes"].append(waste)
            b["durations"].append(tx_duration)
            b["sql_count"] += span_counts[tx_id]
            b["sql_ms"] += sum(sum(d) for d in templates.values())
            if observed_cap and span_counts[tx_id] >= observed_cap:
                b["truncated"] += 1
            if max_repeat > b["worst_repeat"]:
                b["worst_repeat"] = max_repeat
                b["worst_tx"] = tx_id

        rows: list[EndpointStats] = []
        for endpoint, b in buckets.items():
            calls = len(b["repeats"])
            if calls < self.min_calls:
                continue

            median_waste = statistics.median(b["wastes"])
            median_duration = statistics.median(b["durations"])
            # No duration means no ratio; return zero rather than NaN.
            waste_pct = (
                median_waste / median_duration * 100.0 if median_duration > 0 else 0.0
            )

            worst_tx = b["worst_tx"]
            rows.append(
                EndpointStats(
                    endpoint=endpoint,
                    calls=calls,
                    total_sql_count=b["sql_count"],
                    total_sql_ms=b["sql_ms"],
                    median_repeat=int(statistics.median(b["repeats"])),
                    p95_repeat=_percentile(b["repeats"], 95),
                    max_repeat=max(b["repeats"]),
                    median_waste_ms=median_waste,
                    total_waste_ms=sum(b["wastes"]),
                    median_duration_ms=median_duration,
                    waste_pct=waste_pct,
                    truncated_calls=b["truncated"],
                    worst_transaction_id=worst_tx,
                    worst_trace_id=self._tx_trace.get(worst_tx) if worst_tx else None,
                    worst_templates=self._build_evidence(worst_tx) if worst_tx else [],
                )
            )

        rows.sort(key=lambda r: r.total_waste_ms, reverse=True)

        return AnalysisResult(
            endpoints=rows,
            total_spans=self.total_spans,
            total_transactions=len(self._tx_templates),
            total_sql_ms=self.total_sql_ms,
            observed_span_cap=observed_cap,
            orphan_transactions=orphan,
        )
