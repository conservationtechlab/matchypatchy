"""Tests for MatchEmbeddingThread in match_thread.py."""
import pandas as pd

from matchypatchy.threads.match_thread import MatchEmbeddingThread


class FakeDB:
    """batch_knn stand-in returning fixed neighbors: {roi_id: [(neighbor_id, distance), ...]}"""
    def __init__(self, neighbors):
        self.neighbors = neighbors
        self.calls = []

    def batch_knn(self, query_ids, k=3):
        self.calls.append(list(query_ids))
        return {q: ([n for n, _ in self.neighbors[q]], [d for _, d in self.neighbors[q]])
                for q in query_ids if q in self.neighbors}


def _rois(rows):
    """roi_media frame with the columns MatchEmbeddingThread drops and reads"""
    df = pd.DataFrame(rows, columns=["id", "sequence_id", "individual_id", "viewpoint"])
    for col in ["frame", "bbox_x", "bbox_y", "bbox_w", "bbox_h", "comment", "name", "sex"]:
        df[col] = None
    df["favorite"] = 0
    return df.set_index("id", drop=False).rename_axis(None)


def _run(rois, sequences, neighbors):
    thread = MatchEmbeddingThread(FakeDB(neighbors), rois, sequences)
    results = []
    thread.ranked_queries_return.connect(results.append)
    thread.run()
    return results[0]


def test_neighbors_without_a_roi_are_dropped():
    # roi 99 has an embedding but its roi was deleted with its station
    rois = _rois([(1, 10, None, None), (2, 20, None, None)])
    sequences = {10: [1], 20: [2]}
    neighbors = {1: [(1, 0.0), (99, 0.05), (2, 0.1)],
                 2: [(2, 0.0), (99, 0.05), (1, 0.1)]}

    pairs = _run(rois, sequences, neighbors)

    matched = {roi for pair in pairs for roi, _ in pair.neighbors}
    assert 99 not in matched
    assert matched == {1, 2}


def test_match_without_a_sequence_stands_alone():
    rois = _rois([(1, 10, None, None), (2, None, None, None)])
    sequences = {10: [1], float("nan"): []}
    neighbors = {1: [(1, 0.0), (2, 0.1)]}

    pairs = _run(rois, sequences, neighbors)

    assert len(pairs) == 1
    assert pairs[0].neighbors == [(2, 0.1)]


def _valid(rows, query, neighbors, threshold=50):
    """filter_valid for query rois against {roi id: distance}"""
    thread = MatchEmbeddingThread(FakeDB({}), _rois(rows), {}, threshold=threshold)
    return thread.filter_valid(query, neighbors)


def test_filter_valid_drops_same_individual_and_sequence():
    rows = [(1, 10, 7, None), (2, 20, 7, None), (3, 10, None, None), (4, 30, 8, None)]
    assert _valid(rows, [1], {2: 0.1, 3: 0.1, 4: 0.1}) == {4: 0.1}


def test_filter_valid_unknown_query_individual_allows_any():
    rows = [(1, 10, None, None), (2, 20, 7, None)]
    assert _valid(rows, [1], {2: 0.1}) == {2: 0.1}


def test_filter_valid_needs_same_viewpoint_unless_query_unknown():
    rows = [(1, 10, None, 0), (2, 20, None, 1), (3, 30, None, 0), (4, 40, None, None), (5, 50, None, None)]
    assert _valid(rows, [1], {2: 0.1, 3: 0.1, 4: 0.1}) == {3: 0.1}
    assert _valid(rows, [5], {2: 0.1, 3: 0.1}) == {2: 0.1, 3: 0.1}


def test_filter_valid_any_query_roi_allows_a_neighbor():
    """Roi 3 is the wrong side for query roi 1 but the right one for roi 2"""
    rows = [(1, 10, None, 0), (2, 10, None, 1), (3, 20, None, 1)]
    assert _valid(rows, [1, 2], {3: 0.1}) == {3: 0.1}


def test_filter_valid_distance_threshold_and_table_order():
    # threshold 50 on cosine: distance must be under 0.5 and above 0
    rows = [(1, 10, None, None), (2, 20, None, None), (3, 30, None, None), (4, 40, None, None)]
    result = _valid(rows, [1], {4: 0.2, 3: 0.6, 2: 0.0})
    assert result == {4: 0.2}
    assert list(_valid(rows, [1], {4: 0.2, 2: 0.3, 3: 0.1})) == [2, 3, 4]


def test_sequences_share_knn_calls_without_splitting_one(monkeypatch):
    """Whole sequences are batched up to KNN_BATCH_ROIS rois; IDed sequences aren't queried"""
    import matchypatchy.threads.match_thread as match_thread
    monkeypatch.setattr(match_thread, "KNN_BATCH_ROIS", 3)
    rois = _rois([(1, 10, None, None), (2, 10, None, None), (3, 20, None, None),
                  (4, 30, 5, None), (5, 40, None, None), (6, 40, None, None)])
    sequences = {10: [1, 2], 20: [3], 30: [4], 40: [5, 6]}
    db = FakeDB({r: [(r, 0.0), (r % 6 + 1, 0.1)] for r in range(1, 7)})
    thread = MatchEmbeddingThread(db, rois, sequences)
    results = []
    thread.ranked_queries_return.connect(results.append)
    thread.run()
    assert db.calls == [[1, 2, 3], [5, 6]]
    assert {m.query_sequence_id for m in results[0]} == {10, 20, 40}
