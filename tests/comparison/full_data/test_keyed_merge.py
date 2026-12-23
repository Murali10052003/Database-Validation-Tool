"""Merge-join over two key-ordered streams: every outcome, ordering and memory behaviour."""

from __future__ import annotations

import random

import pytest

from app.comparison.full_data.keyed_merge import (
    KeyedMerger,
    MergeKind,
    OrderViolation,
    merge,
)
from app.comparison.full_data.keys import KeyTypeMismatch

K = MergeKind


def rows(*items):
    """``(key, hash)`` rows; an item is ``key`` or ``(key, hash)`` (hash defaults to the key)."""
    out = []
    for item in items:
        key, digest = item if isinstance(item, tuple) and len(item) == 2 else (item, item)
        out.append(((key,), bytes([digest % 256]) if isinstance(digest, int) else digest))
    return out


def kinds(events):
    return [(e.kind, e.key[0]) for e in events]


def test_both_sides_empty():
    counts, events = merge([], [])
    assert events == [] and counts.as_dict() == dict.fromkeys(counts.as_dict(), 0)


def test_identical_sides_all_match():
    counts, events = merge(rows(1, 2, 3), rows(1, 2, 3))
    assert events == [] and (counts.matched, counts.source_rows, counts.target_rows) == (3, 3, 3)


def test_empty_target_means_everything_is_missing():
    counts, events = merge(rows(1, 2, 3), [])
    assert kinds(events) == [(K.MISSING_IN_TARGET, 1), (K.MISSING_IN_TARGET, 2),
                             (K.MISSING_IN_TARGET, 3)]
    assert (counts.missing_in_target, counts.source_rows, counts.target_rows) == (3, 3, 0)


def test_empty_source_means_everything_is_extra():
    counts, events = merge([], rows(1, 2))
    assert kinds(events) == [(K.EXTRA_IN_TARGET, 1), (K.EXTRA_IN_TARGET, 2)]
    assert counts.extra_in_target == 2


def test_interleaved_missing_extra_changed_and_matching_rows():
    source = rows(1, 2, (3, 30), 5, 6, 8)
    target = rows(2, (3, 31), 4, 5, 7, 8, 9)
    counts, events = merge(source, target)
    assert kinds(events) == [
        (K.MISSING_IN_TARGET, 1), (K.CHANGED, 3), (K.EXTRA_IN_TARGET, 4),
        (K.MISSING_IN_TARGET, 6), (K.EXTRA_IN_TARGET, 7), (K.EXTRA_IN_TARGET, 9)]
    assert (counts.matched, counts.changed, counts.missing_in_target, counts.extra_in_target) \
        == (3, 1, 2, 3)
    assert counts.mismatches == 6


def test_matches_are_only_emitted_on_request():
    _, events = merge(rows(1, 2), rows(1, 3), include_matches=True)
    assert kinds(events) == [(K.MATCH, 1), (K.MISSING_IN_TARGET, 2), (K.EXTRA_IN_TARGET, 3)]


def test_a_repeated_source_key_is_a_duplicate_and_the_first_row_is_compared():
    counts, events = merge(rows((1, 10), (1, 99), 2), rows((1, 10), 2))
    assert kinds(events) == [(K.DUPLICATE_SOURCE, 1)]
    assert (counts.matched, counts.duplicate_source_keys, counts.source_rows) == (2, 1, 3)


def test_a_repeated_target_key_is_a_duplicate_even_when_the_source_has_it_once():
    counts, events = merge(rows(1, 2), rows(1, 1, 1, 2))
    assert kinds(events) == [(K.DUPLICATE_TARGET, 1), (K.DUPLICATE_TARGET, 1)]
    assert (counts.duplicate_target_keys, counts.target_rows, counts.matched) == (2, 4, 2)


def test_duplicates_on_both_sides_are_counted_per_side():
    counts, _ = merge(rows(1, 1), rows(1, 1, 1))
    assert (counts.duplicate_source_keys, counts.duplicate_target_keys, counts.matched) == (1, 2, 1)


def test_a_duplicate_split_across_batches_is_still_found():
    merger = KeyedMerger()
    merger.push_source(rows(1))
    events = merger.push_source(rows(1, 2))
    assert kinds(events) == [(K.DUPLICATE_SOURCE, 1)]


def test_a_key_that_goes_backwards_raises_an_order_violation_for_either_side():
    with pytest.raises(OrderViolation) as source_error:
        merge(rows(1, 3, 2), rows(1, 2, 3))
    assert source_error.value.side == "source" and source_error.value.rows_seen == 3
    with pytest.raises(OrderViolation) as target_error:
        merge(rows(1, 2, 3), rows(2, 1))
    assert target_error.value.side == "target"
    assert "key order mismatch between engines" in str(target_error.value)


def test_an_order_violation_does_not_leak_key_values():
    keys = [(("SECRET-9",), b"x"), (("SECRET-1",), b"x")]
    with pytest.raises(OrderViolation) as error:
        merge(keys, [])
    assert "SECRET" not in str(error.value)


def test_an_order_violation_across_batches_is_detected():
    merger = KeyedMerger()
    merger.push_source(rows(5, 6))
    with pytest.raises(OrderViolation):
        merger.push_source(rows(4))


def test_incomparable_key_types_raise_a_type_mismatch():
    with pytest.raises(KeyTypeMismatch):
        merge([(("a",), b"x")], [((1,), b"x")])


# -- incremental driving ---------------------------------------------------------------


def test_starved_names_the_side_the_merge_is_waiting_for():
    merger = KeyedMerger()
    assert merger.starved() == {"source", "target"} and not merger.finished
    merger.push_source(rows(1, 2))
    assert merger.starved() == {"target"}
    merger.push_target(rows(1))
    assert merger.starved() == {"target"} and merger.buffered_rows == 1  # 2 waits for target
    merger.end_target()
    assert merger.counts.missing_in_target == 1 and merger.starved() == {"source"}
    merger.end_source()
    assert merger.finished and not merger.starved()


def test_pushing_to_an_ended_side_is_an_error():
    merger = KeyedMerger()
    merger.end_source()
    with pytest.raises(ValueError, match="already ended"):
        merger.push_source(rows(1))


def test_a_lockstep_driver_keeps_memory_at_one_batch():
    merger = KeyedMerger()
    batch, peak, mismatches = 100, 0, 0
    for start in range(0, 50_000, batch):
        chunk = rows(*range(start, start + batch))
        mismatches += len(merger.push_source(chunk))
        mismatches += len(merger.push_target(chunk))
        peak = max(peak, merger.buffered_rows)
    merger.end_source()
    merger.end_target()
    assert merger.counts.matched == 50_000 and mismatches == 0
    assert peak <= batch


@pytest.mark.parametrize("seed", range(25))
def test_merge_matches_a_naive_reference_whatever_the_batching(seed):
    rng = random.Random(seed)
    universe = range(60)
    source = {k: rng.randrange(3) for k in universe if rng.random() < 0.6}
    target = {k: (v if rng.random() < 0.7 else v + 1) for k, v in source.items()
              if rng.random() < 0.8}
    target.update({k: 0 for k in universe if k not in source and rng.random() < 0.2})
    src, tgt = sorted(source.items()), sorted(target.items())

    expected = {
        "missing": sorted(k for k in source if k not in target),
        "extra": sorted(k for k in target if k not in source),
        "changed": sorted(k for k in source if k in target and source[k] != target[k]),
        "matched": sum(1 for k in source if k in target and source[k] == target[k]),
    }
    reference_counts, reference_events = merge(rows(*src), rows(*tgt))

    merger = KeyedMerger()
    events, s, t = [], list(rows(*src)), list(rows(*tgt))
    while s or t:  # random chunk sizes, random side order
        side, pool = rng.choice([("source", s), ("target", t)])
        take = rng.randint(1, 7)
        chunk, pool[:] = pool[:take], pool[take:]
        events += merger.push(side, chunk) if chunk else []
    events += merger.end_source() + merger.end_target()

    for counts, event_list in ((reference_counts, reference_events), (merger.counts, events)):
        by_kind = {kind: sorted(e.key[0] for e in event_list if e.kind == kind)
                   for kind in (K.MISSING_IN_TARGET, K.EXTRA_IN_TARGET, K.CHANGED)}
        assert by_kind[K.MISSING_IN_TARGET] == expected["missing"]
        assert by_kind[K.EXTRA_IN_TARGET] == expected["extra"]
        assert by_kind[K.CHANGED] == expected["changed"]
        assert counts.matched == expected["matched"]
        assert (counts.source_rows, counts.target_rows) == (len(src), len(tgt))
    assert merger.finished


def test_opaque_refs_travel_with_their_rows_to_the_events():
    merger = KeyedMerger()
    events = merger.push_source(rows((1, 1), (2, 2), (3, 3)), refs=["s1", "s2", "s3"])
    events += merger.push_target(rows((2, 9), (3, 3), (4, 4)), refs=["t2", "t3", "t4"])
    events += merger.end_source() + merger.end_target()
    by_kind = {(e.kind, e.key[0]): (e.source_ref, e.target_ref) for e in events}
    assert by_kind == {
        (K.MISSING_IN_TARGET, 1): ("s1", None),
        (K.CHANGED, 2): ("s2", "t2"),
        (K.EXTRA_IN_TARGET, 4): (None, "t4"),
    }


def test_refs_are_optional_and_default_to_none():
    _counts, events = merge(rows((1, 1)), rows((1, 2)))
    assert [(e.source_ref, e.target_ref) for e in events] == [(None, None)]

