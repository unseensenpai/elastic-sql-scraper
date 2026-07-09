"""
Tests for analyzer.py.

The critical behaviour: N+1 means repeats WITHIN a transaction, and nothing
else. The same query repeating across transactions is normal -- it only means
the endpoint was called many times.
"""

import pytest

from analyzer import (
    NPlusOneAnalyzer,
    has_single_param_in,
    normalize_sql,
)


# ---------------------------------------------------------------------------
# normalize_sql
# ---------------------------------------------------------------------------
def test_normalize_collapses_multi_param_in():
    sql = 'select N0."ID" from "CUSTOMER" N0 where N0."ID" in (@p0,@p1,@p2)'
    assert normalize_sql(sql) == 'select N0."ID" from "CUSTOMER" N0 where N0."ID" in (@p?)'


def test_normalize_collapses_single_param_in():
    sql = 'select N0."ID" from "CUSTOMER" N0 where N0."ID" in (@p0)'
    assert normalize_sql(sql) == 'select N0."ID" from "CUSTOMER" N0 where N0."ID" in (@p?)'


def test_single_and_multi_param_share_template():
    """Same query, different parameter counts -> must collapse to one template."""
    a = normalize_sql('select * from "X" where "ID" in (@p0)')
    b = normalize_sql('select * from "X" where "ID" in (@p0,@p1,@p2)')
    assert a == b


def test_normalize_squashes_whitespace():
    assert normalize_sql("select   a\n  from  b") == "select a from b"


def test_normalize_handles_none_and_empty():
    assert normalize_sql(None) == ""
    assert normalize_sql("") == ""


# ---------------------------------------------------------------------------
# has_single_param_in -- must be read from the ORIGINAL sql, because
# normalization erases this distinction.
# ---------------------------------------------------------------------------
def test_single_param_in_detected_on_original_sql():
    assert has_single_param_in('where "ID" in (@p0)') is True


def test_multi_param_in_is_not_single():
    assert has_single_param_in('where "ID" in (@p0,@p1)') is False


def test_single_param_in_is_case_insensitive_and_space_tolerant():
    assert has_single_param_in('WHERE "ID" IN ( @p12 )') is True


def test_single_param_in_false_on_normalized_sql():
    """The flag is unreadable once normalized -- hence the original is kept."""
    assert has_single_param_in('where "ID" in (@p?)') is False


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------
SQL_A = 'select N0."ID" from "CURRENCY" N0 where N0."ID" in (@p0)'
SQL_B = 'select N0."ID" from "CUSTOMER" N0 where N0."ID" in (@p0)'


def span(tx_id, sql, duration_ms, endpoint="POST Foo/Bar", trace_id="trace-1"):
    return {
        "transaction_id": tx_id,
        "trace_id": trace_id,
        "sql": sql,
        "duration_ms": duration_ms,
        "endpoint": endpoint,
    }


def build(spans, transactions=None, min_calls=1):
    """
    spans: outputs of span()
    transactions: tx_id -> duration_ms (defaults to 100ms per transaction)
    """
    a = NPlusOneAnalyzer(min_calls=min_calls)
    seen = {}
    for s in spans:
        a.add_span(
            transaction_id=s["transaction_id"],
            trace_id=s["trace_id"],
            sql=s["sql"],
            duration_ms=s["duration_ms"],
        )
        seen[s["transaction_id"]] = s["endpoint"]
    for tx_id, endpoint in seen.items():
        dur = (transactions or {}).get(tx_id, 100.0)
        a.add_transaction(transaction_id=tx_id, endpoint=endpoint, duration_ms=dur)
    return a.finalize()


def endpoint_row(result, name="POST Foo/Bar"):
    for row in result.endpoints:
        if row.endpoint == name:
            return row
    raise AssertionError(f"endpoint not found: {name}")


# ---------------------------------------------------------------------------
# THE core test: respecting the transaction boundary
# ---------------------------------------------------------------------------
def test_same_sql_across_different_transactions_is_not_waste():
    """
    The old bug: 5 separate calls, one query each -> "repeat_count=5, N+1!"
    The truth: every transaction is clean, waste is zero.
    """
    spans = [span(f"tx{i}", SQL_A, 10.0) for i in range(5)]
    row = endpoint_row(build(spans))

    assert row.calls == 5
    assert row.median_repeat == 1
    assert row.max_repeat == 1
    assert row.total_waste_ms == 0.0
    assert row.waste_pct == 0.0


def test_same_sql_within_one_transaction_is_waste():
    """One transaction, same query 5 times -> 4 of them are waste."""
    spans = [span("tx1", SQL_A, 10.0) for _ in range(5)]
    row = endpoint_row(build(spans))

    assert row.calls == 1
    assert row.median_repeat == 5
    assert row.max_repeat == 5
    # (5 - 1) * median(10,10,10,10,10) = 40
    assert row.total_waste_ms == pytest.approx(40.0)


def test_waste_uses_median_duration_not_mean():
    """A single outlier must not inflate total waste."""
    durations = [1.0, 1.0, 1.0, 1000.0]
    spans = [span("tx1", SQL_A, d) for d in durations]
    row = endpoint_row(build(spans))

    # median(1,1,1,1000) = 1.0  ->  (4-1) * 1.0 = 3.0
    assert row.total_waste_ms == pytest.approx(3.0)


def test_waste_sums_across_distinct_templates():
    """If two templates repeat in one transaction, both count."""
    spans = [span("tx1", SQL_A, 10.0) for _ in range(3)]
    spans += [span("tx1", SQL_B, 4.0) for _ in range(5)]
    row = endpoint_row(build(spans))

    # A: (3-1)*10 = 20 ; B: (5-1)*4 = 16
    assert row.total_waste_ms == pytest.approx(36.0)
    # max_repeat reflects the most-repeated template
    assert row.max_repeat == 5


def test_single_occurrence_template_contributes_no_waste():
    spans = [span("tx1", SQL_A, 10.0), span("tx1", SQL_B, 7.0)]
    row = endpoint_row(build(spans))

    assert row.max_repeat == 1
    assert row.total_waste_ms == 0.0


# ---------------------------------------------------------------------------
# waste_pct -- the inefficiency lens
# ---------------------------------------------------------------------------
def test_waste_pct_is_ratio_of_transaction_duration():
    spans = [span("tx1", SQL_A, 10.0) for _ in range(5)]  # waste = 40ms
    row = endpoint_row(build(spans, transactions={"tx1": 200.0}))

    assert row.waste_pct == pytest.approx(20.0)  # 40 / 200


def test_high_volume_healthy_endpoint_has_zero_waste_pct():
    """
    The heavily-called healthy endpoint: 500 calls, one query each.
    Total SQL time is large, waste is zero.
    """
    spans = [span(f"tx{i}", SQL_A, 20.0) for i in range(500)]
    row = endpoint_row(build(spans))

    assert row.calls == 500
    assert row.waste_pct == 0.0
    assert row.total_waste_ms == 0.0


def test_low_volume_wasteful_endpoint_has_high_waste_pct():
    """The rarely-called wasteful endpoint: few calls, heavy waste."""
    spans = []
    for i in range(3):
        spans += [span(f"tx{i}", SQL_A, 30.0) for _ in range(5)]
    row = endpoint_row(build(spans, transactions={f"tx{i}": 200.0 for i in range(3)}))

    assert row.calls == 3
    # each call: (5-1)*30 = 120ms waste against a 200ms duration -> 60%
    assert row.waste_pct == pytest.approx(60.0)


def test_waste_pct_zero_when_transaction_duration_missing():
    """No duration means no division: return zero, not NaN or an exception."""
    spans = [span("tx1", SQL_A, 10.0) for _ in range(5)]
    row = endpoint_row(build(spans, transactions={"tx1": 0.0}))

    assert row.waste_pct == 0.0
    assert row.total_waste_ms == pytest.approx(40.0)


# ---------------------------------------------------------------------------
# median vs max -- data-dependent N+1
# ---------------------------------------------------------------------------
def test_median_low_max_high_data_dependent_nplusone():
    """
    Most calls are clean, one explodes. The median hides it, the max catches
    it. The report must show both.
    """
    spans = []
    for i in range(9):  # 9 clean calls
        spans.append(span(f"tx{i}", SQL_A, 5.0))
    spans += [span("tx_bad", SQL_A, 5.0) for _ in range(50)]  # 1 bad call

    row = endpoint_row(build(spans))

    assert row.calls == 10
    assert row.median_repeat == 1
    assert row.max_repeat == 50
    assert row.total_waste_ms == pytest.approx(49 * 5.0)


def test_p95_repeat_reported():
    spans = []
    for i in range(19):
        spans.append(span(f"tx{i}", SQL_A, 5.0))
    spans += [span("tx_bad", SQL_A, 5.0) for _ in range(100)]

    row = endpoint_row(build(spans))
    assert row.max_repeat == 100
    assert row.p95_repeat >= row.median_repeat


# ---------------------------------------------------------------------------
# Span cap (truncation)
# ---------------------------------------------------------------------------
def test_truncated_transactions_flagged_at_observed_cap():
    """
    APM agents cap spans per transaction. The cap's signature: more than one
    transaction stops at exactly the same span count.
    Transactions hitting the cap have a worse real N+1 than reported.
    """
    a = NPlusOneAnalyzer(min_calls=1)
    for tx in ("tx_capped_1", "tx_capped_2"):  # both hit the cap
        for i in range(50):
            a.add_span(tx, "trace-x", f"select {i} from t", 1.0)
        a.add_transaction(tx, "POST Foo/Bar", 100.0)

    for i in range(10):  # a normal tx
        a.add_span("tx_ok", "trace-2", f"select {i} from t", 1.0)
    a.add_transaction("tx_ok", "POST Foo/Bar", 100.0)

    result = a.finalize()
    assert result.observed_span_cap == 50
    assert endpoint_row(result).truncated_calls == 2


def test_single_largest_transaction_is_not_a_cap():
    """
    Being the single largest transaction is not a cap. Otherwise every report
    would falsely flag its biggest transaction as truncated.
    """
    a = NPlusOneAnalyzer(min_calls=1)
    for i in range(50):
        a.add_span("tx_big", "trace-1", f"select {i} from t", 1.0)
    a.add_transaction("tx_big", "POST Foo/Bar", 100.0)

    for i in range(10):
        a.add_span("tx_small", "trace-2", f"select {i} from t", 1.0)
    a.add_transaction("tx_small", "POST Foo/Bar", 100.0)

    result = a.finalize()
    assert result.observed_span_cap == 0
    assert endpoint_row(result).truncated_calls == 0


def test_no_truncation_when_no_transaction_hits_cap():
    spans = [span("tx1", SQL_A, 1.0) for _ in range(3)]
    result = build(spans)
    assert endpoint_row(result).truncated_calls == 0


# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------
def test_worst_transaction_evidence_captured():
    spans = [span("tx_clean", SQL_A, 5.0)]
    spans += [span("tx_worst", SQL_A, 5.0, trace_id="trace-worst") for _ in range(20)]
    spans += [span("tx_worst", SQL_B, 3.0, trace_id="trace-worst") for _ in range(4)]

    row = endpoint_row(build(spans))

    assert row.worst_transaction_id == "tx_worst"
    assert row.worst_trace_id == "trace-worst"
    top = row.worst_templates[0]
    assert top["count"] == 20
    assert "CURRENCY" in top["sql"]


def test_evidence_marks_single_param_in_flag():
    spans = [span("tx1", SQL_A, 5.0) for _ in range(6)]
    row = endpoint_row(build(spans))
    assert row.worst_templates[0]["single_param_in"] is True


# ---------------------------------------------------------------------------
# Orphan spans / min_calls / general sanity
# ---------------------------------------------------------------------------
def test_orphan_spans_grouped_under_unknown_endpoint():
    """Spans whose transaction document never arrived must not vanish."""
    a = NPlusOneAnalyzer(min_calls=1)
    a.add_span("tx_orphan", "trace-x", SQL_A, 5.0)
    result = a.finalize()

    assert result.orphan_transactions == 1
    row = endpoint_row(result, NPlusOneAnalyzer.UNKNOWN_ENDPOINT)
    assert row.calls == 1


def test_min_calls_filters_rare_endpoints():
    spans = [span("tx1", SQL_A, 5.0, endpoint="POST Rare/One")]
    spans += [span(f"tx{i}", SQL_A, 5.0, endpoint="POST Common/Two") for i in range(2, 5)]

    result = build(spans, min_calls=2)
    names = [r.endpoint for r in result.endpoints]

    assert "POST Common/Two" in names
    assert "POST Rare/One" not in names


def test_endpoints_sorted_by_total_waste_desc():
    spans = [span("tx1", SQL_A, 1.0) for _ in range(3)]          # waste 2
    spans += [span("tx2", SQL_A, 50.0) for _ in range(3)]        # waste 100
    for s in spans[:3]:
        s["endpoint"] = "POST Small/One"
    for s in spans[3:]:
        s["endpoint"] = "POST Big/Two"

    result = build(spans)
    assert result.endpoints[0].endpoint == "POST Big/Two"


def test_spans_without_sql_are_ignored():
    a = NPlusOneAnalyzer(min_calls=1)
    a.add_span("tx1", "trace-1", "", 5.0)
    a.add_span("tx1", "trace-1", None, 5.0)
    a.add_span("tx1", "trace-1", SQL_A, 5.0)
    a.add_transaction("tx1", "POST Foo/Bar", 100.0)

    row = endpoint_row(a.finalize())
    assert row.total_sql_count == 1


def test_totals_reported():
    spans = [span("tx1", SQL_A, 10.0), span("tx2", SQL_B, 5.0)]
    result = build(spans)

    assert result.total_spans == 2
    assert result.total_transactions == 2
    assert result.total_sql_ms == pytest.approx(15.0)
