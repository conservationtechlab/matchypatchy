"""Tests for matchypatchy.threads.reid_thread"""
import sys
import types
from types import SimpleNamespace

import numpy as np
import pytest
import pandas as pd


if "animl" not in sys.modules:
    animl_stub = types.ModuleType("animl")
    animl_stub.load_classifier = lambda *args, **kwargs: (None, None)
    animl_stub.load_reid = lambda *args, **kwargs: None
    animl_stub.softmax = lambda x: x
    animl_stub.Cancelled = type("Cancelled", (Exception,), {})
    sys.modules["animl"] = animl_stub

from matchypatchy.threads import reid_thread  # noqa: E402


class SignalSpy:
    def __init__(self):
        self.calls = []

    def emit(self, *args):
        self.calls.append(args)


class FakeModel:
    """Stand-in ONNX model: the predicted class is the number stored in each image."""

    def get_inputs(self):
        return [SimpleNamespace(name="input")]

    def run(self, _output_names, feed):
        images = feed["input"]
        logits = np.zeros((len(images), 10))
        for i, image in enumerate(images):
            logits[i, int(image)] = 10.0
        return [logits]


class FakeDB:
    def __init__(self):
        self.edit_row_calls = []
        self.batch_edits = 0

    def batch_edit(self, table, updates, **kwargs):
        """Recorded as one call per row, so tests can check each roi's edit"""
        self.batch_edits += 1
        for row_id, replace in updates.items():
            self.edit_row_calls.append((table, row_id, replace))
        return True


class FakeBatches:
    """
    Stand-in for animl.iter_manifest_batches: (batch, failed) pairs as animl's loader yields them,
    the batch being (images, filepaths, frames, hw, manifest rows) and failed the positional rows of
    unreadable files. The "image" is the digit in the file name, so results show which file they came from
    """
    unreadable = set()

    def __init__(self, manifest, *_args, batch_size=1, **_kwargs):
        self.manifest = manifest.reset_index(drop=True)
        self.batch_size = batch_size

    def __iter__(self):
        for start in range(0, len(self.manifest), self.batch_size):
            rows = self.manifest.iloc[start:start + self.batch_size]
            failed = [start + i for i, f in enumerate(rows["filepath"]) if f in self.unreadable]
            ok = [start + i for i in range(len(rows)) if start + i not in failed]
            files = self.manifest.loc[ok, "filepath"].tolist()
            images = np.array([int(f.split("_")[1][0]) for f in files])
            yield ((images, files, None, None, np.array(ok)) if ok else None), failed


def _stream(run, field):
    """
    Stand-in for animl.classify_batches / embed_batches: runs each loaded batch through run and
    yields what animl does (field holding the outputs, rows, failed, progress); Cancelled before a
    batch when should_cancel says so
    """
    def _batches(model, batches, should_cancel=None, **_kwargs):
        done = 0
        for index, (batch, failed) in enumerate(batches):
            if should_cancel is not None and should_cancel():
                raise reid_thread.animl.Cancelled(None, index)
            done += len(failed) + (0 if batch is None else len(batch[0]))
            yield SimpleNamespace(**{field: None if batch is None else run(model, batch)},
                                  rows=[] if batch is None else list(batch[4]),
                                  failed=failed, progress=SimpleNamespace(items_done=done))
    return _batches


def _make_thread(monkeypatch, n_rois, unreadable=()):
    db = FakeDB()
    monkeypatch.setattr(reid_thread, "get_path", lambda *_a, **_k: "/fake/model.onnx")
    monkeypatch.setattr(reid_thread.animl, "load_classifier", lambda *_a, **_k: (FakeModel(), None))
    monkeypatch.setattr(FakeBatches, "unreadable", set(unreadable))
    monkeypatch.setattr(reid_thread.animl, "iter_manifest_batches", FakeBatches, raising=False)
    monkeypatch.setattr(reid_thread.animl, "classify_batches", _stream(
        lambda model, batch: model.run(None, {"input": batch[0]})[0], "predictions"), raising=False)
    monkeypatch.setattr(reid_thread.animl, "embed_batches", _stream(
        lambda _model, batch: batch[0][:, None].astype(float), "embeddings"), raising=False)

    thread = reid_thread.ReIDThread.__new__(reid_thread.ReIDThread)
    thread.mpDB = db
    thread.device = "cpu"
    thread.batch_size = 1
    thread.decode_processes = 0
    thread.viewpoint_filepath = "/fake/viewpoint.onnx"
    # (resize, normalize) as get_model_params returns them
    thread.viewpoint_params = (480, True)
    thread.reid_filepath = None
    thread.reid_params = (440, True)
    thread.reid_key = None
    thread.isInterruptionRequested = lambda: False
    thread.progress_update = SignalSpy()
    thread.failed = set()

    thread.rois = pd.DataFrame({
        "roi_id": list(range(n_rois)),
        "viewpoint": [None] * n_rois,
        "bbox_x": [0.1] * n_rois,
        "filepath": [f"/img_{i}.jpg" for i in range(n_rois)],
    })
    return thread, db


class TestGetViewpointBatching:
    def test_manifest_dataloader_attribute_no_longer_used(self):
        """animl.ManifestDataloader does not exist in the installed animl-lite
        package; the fix must reference ManifestGenerator instead."""
        assert not hasattr(reid_thread.animl, "ManifestDataloader")

    def test_each_roi_gets_its_own_viewpoint(self, monkeypatch):
        thread, db = _make_thread(monkeypatch, n_rois=7)

        thread.get_viewpoint()

        # the fake model's answer is the ROI's own image number
        assert [(call[1], call[2]["viewpoint"]) for call in db.edit_row_calls] == [(i, i) for i in range(7)]

    def test_unreadable_file_does_not_shift_later_viewpoints(self, monkeypatch):
        thread, db = _make_thread(monkeypatch, n_rois=4, unreadable={"/img_1.jpg"})

        thread.get_viewpoint()

        assert [(call[1], call[2]["viewpoint"]) for call in db.edit_row_calls] == [(0, 0), (2, 2), (3, 3)]
        assert thread.failed == {"/img_1.jpg"}

    def test_roi_without_box_is_skipped(self, monkeypatch):
        thread, db = _make_thread(monkeypatch, n_rois=3)
        thread.rois.loc[1, "bbox_x"] = -1

        thread.get_viewpoint()

        assert [call[1] for call in db.edit_row_calls] == [0, 2]

    def test_progress_reaches_end_when_last_files_fail(self, monkeypatch):
        """Skipped rois still move the bar, it stalled below 100 when the last files were unreadable"""
        thread, db = _make_thread(monkeypatch, n_rois=4, unreadable={"/img_2.jpg", "/img_3.jpg"})
        thread.rois.loc[0, "bbox_x"] = -1

        thread.get_viewpoint()

        assert thread.progress_update.calls == [(50,), (75,), (100,)]

    def test_cancel_stops_between_batches(self, monkeypatch):
        thread, db = _make_thread(monkeypatch, n_rois=6)
        thread.batch_size = 2
        # Cancel pressed while the first batch's viewpoints are saved
        thread.isInterruptionRequested = lambda: bool(db.edit_row_calls)

        thread.get_viewpoint()

        assert [call[1] for call in db.edit_row_calls] == [0, 1]
        assert thread.progress_update.calls == [(33,)]

    def test_batches_pair_each_viewpoint_with_its_roi(self, monkeypatch):
        """With several rois per batch and an unreadable one among them, each result goes to its own roi"""
        thread, db = _make_thread(monkeypatch, n_rois=5, unreadable={"/img_1.jpg"})
        thread.batch_size = 3

        thread.get_viewpoint()

        assert [(call[1], call[2]["viewpoint"]) for call in db.edit_row_calls] == [(0, 0), (2, 2), (3, 3), (4, 4)]
        # one write per batch
        assert db.batch_edits == 2

    def test_skips_when_no_viewpoint_model_selected(self, monkeypatch):
        thread, db = _make_thread(monkeypatch, n_rois=3)
        thread.viewpoint_filepath = None

        thread.get_viewpoint()

        assert db.edit_row_calls == []


class TestGetEmbeddings:
    def test_unreadable_file_is_skipped(self, monkeypatch):
        thread, db = _make_thread(monkeypatch, n_rois=3, unreadable={"/img_1.jpg"})
        thread.reid_filepath = "/fake/miew.onnx"
        thread.rois["emb"] = 0
        db.add_emb_calls = []
        db.add_emb = lambda roi_ids, emb, model=None: db.add_emb_calls.extend(roi_ids)
        monkeypatch.setattr(reid_thread.animl, "load_reid", lambda *_a, **_k: None, raising=False)

        thread.get_embeddings()

        assert db.add_emb_calls == [0, 2]
        assert thread.failed == {"/img_1.jpg"}
        # the unreadable roi still moved the bar, and it ends full
        assert thread.progress_update.calls == [(33,), (67,), (100,)]


def test_viewpoint_and_embeddings_with_real_animl(tmp_path, monkeypatch):
    """Runs both steps on animl's real loader and classify/embed_batches; the stand-ins can't catch API changes"""
    if not hasattr(reid_thread.animl, "classify_batches"):
        pytest.skip("needs the real animl package")
    from PIL import Image

    class Session:
        def get_inputs(self):
            return [SimpleNamespace(name="input")]

        def run(self, _names, feed):
            out = np.zeros((len(feed["input"]), 2), np.float32)
            out[:, 1] = 1  # class 1, also used as the embedding
            return [out]

    good = tmp_path / "ok.jpg"
    Image.new("RGB", (64, 48)).save(good)
    thread, db = _make_thread(monkeypatch, n_rois=3)
    # back to the real loader and batch functions; _make_thread patched them
    monkeypatch.undo()
    monkeypatch.setattr(reid_thread.animl, "load_classifier", lambda *_a, **_k: (Session(), None))
    monkeypatch.setattr(reid_thread.animl, "load_reid", lambda *_a, **_k: Session())
    thread.viewpoint_params = thread.reid_params = (32, True)
    thread.batch_size = 2
    thread.rois = thread.rois.assign(filepath=[str(good), str(tmp_path / "missing.jpg"), str(good)],
                                     bbox_y=0.1, bbox_w=0.5, bbox_h=0.5, emb=0)
    thread.reid_filepath = "/fake/miew.onnx"
    db.add_emb_calls = []
    db.add_emb = lambda roi_ids, embs, model=None: db.add_emb_calls.extend(zip(roi_ids, map(list, embs)))

    thread.get_viewpoint()
    thread.get_embeddings()

    assert [(call[1], call[2]["viewpoint"]) for call in db.edit_row_calls] == [(0, 1), (2, 1)]
    assert db.add_emb_calls == [(0, [0, 1]), (2, [0, 1])]
    assert thread.failed == {str(tmp_path / "missing.jpg")}
