"""
Tests for matchypatchy.database.mpdb — MatchyPatchyDB class and thread safety.
"""
import shutil
import threading
import sqlite3
from unittest.mock import MagicMock

import numpy as np
import pytest
from chromadb.api.client import SharedSystemClient

from matchypatchy.database.mpdb import MatchyPatchyDB


# ---------------------------------------------------------------------------
# Initialisation
# ---------------------------------------------------------------------------

class TestInitialisation:
    def test_creates_sqlite_file(self, tmp_db):
        db, path = tmp_db
        assert (path / "matchypatchy.db").is_file()

    def test_creates_chroma_directory(self, tmp_db):
        db, path = tmp_db
        assert (path / "emb.db").is_dir()

    def test_key_is_set(self, tmp_db):
        db, _ = tmp_db
        assert db.key is not None
        assert len(db.key) > 0

    def test_default_region_created(self, tmp_db):
        db, _ = tmp_db
        rows = db.select("region")
        assert len(rows) >= 1
        names = [r[1] for r in rows]
        assert "Default Region" in names

    def test_default_survey_created(self, tmp_db):
        db, _ = tmp_db
        rows = db.select("survey")
        assert len(rows) >= 1
        names = [r[1] for r in rows]
        assert "Default Survey" in names

    def test_reopen_existing_database(self, tmp_path, null_logger):
        """Opening the same directory a second time should reuse the existing DB."""
        db1 = MatchyPatchyDB(str(tmp_path))
        original_key = db1.key
        db1.close()

        db2 = MatchyPatchyDB(str(tmp_path))
        assert db2.key == original_key
        db2.close()


class TestOpenInvalidDatabase:
    """Opening a folder that holds an incomplete or foreign database is rejected without changing it"""

    def test_sqlite_without_embeddings_is_rejected(self, tmp_path, null_logger):
        db1 = MatchyPatchyDB(str(tmp_path))
        db1.close()
        shutil.rmtree(tmp_path / "emb.db")

        db2 = MatchyPatchyDB(str(tmp_path))
        assert db2.key is False
        db2.close()
        # no second metadata row and no new embedding database
        conn = sqlite3.connect(tmp_path / "matchypatchy.db")
        assert conn.execute("SELECT COUNT(*) FROM metadata").fetchone()[0] == 1
        conn.close()
        assert not (tmp_path / "emb.db").exists()

    def test_embeddings_without_sqlite_is_rejected(self, tmp_path, null_logger):
        db1 = MatchyPatchyDB(str(tmp_path))
        db1.close()
        (tmp_path / "matchypatchy.db").unlink()

        db2 = MatchyPatchyDB(str(tmp_path))
        assert db2.key is False
        db2.close()
        assert not (tmp_path / "matchypatchy.db").exists()

    def test_sqlite_without_metadata_is_rejected(self, tmp_path, null_logger):
        db1 = MatchyPatchyDB(str(tmp_path))
        db1.close()
        (tmp_path / "matchypatchy.db").unlink()
        conn = sqlite3.connect(tmp_path / "matchypatchy.db")
        conn.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()

        db2 = MatchyPatchyDB(str(tmp_path))
        assert db2.key is False
        db2.close()

    def test_non_sqlite_file_is_rejected(self, tmp_path, null_logger):
        db1 = MatchyPatchyDB(str(tmp_path))
        db1.close()
        (tmp_path / "matchypatchy.db").write_bytes(b"not a database" * 100)

        db2 = MatchyPatchyDB(str(tmp_path))
        assert db2.key is False
        db2.close()

    def test_embedding_folder_without_collection_is_rejected(self, tmp_path, null_logger):
        db1 = MatchyPatchyDB(str(tmp_path))
        db1.close()
        shutil.rmtree(tmp_path / "emb.db")
        (tmp_path / "emb.db").mkdir()
        # chroma caches clients per path in-process, clear it to behave like a fresh launch
        SharedSystemClient.clear_system_cache()

        db2 = MatchyPatchyDB(str(tmp_path))
        assert db2.key is False
        db2.close()


# ---------------------------------------------------------------------------
# Thread-local connections
# ---------------------------------------------------------------------------

class TestThreadLocalConnections:
    def test_main_thread_gets_connection(self, tmp_db):
        db, _ = tmp_db
        conn = db.db
        assert conn is not None
        assert isinstance(conn, sqlite3.Connection)

    def test_different_threads_get_different_connections(self, tmp_db):
        db, _ = tmp_db
        main_conn = db.db

        thread_conn_holder = []

        def get_conn():
            thread_conn_holder.append(db.db)
            db.close()  # close thread-local connection

        t = threading.Thread(target=get_conn)
        t.start()
        t.join()

        assert thread_conn_holder[0] is not main_conn

    def test_concurrent_reads(self, populated_db):
        """Multiple threads reading from the database should not raise."""
        db, _, ids = populated_db
        errors = []

        def read_media():
            try:
                rows = db.select("media")
                assert rows is not None
            except Exception as exc:
                errors.append(exc)
            finally:
                db.close()

        threads = [threading.Thread(target=read_media) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Thread errors: {errors}"

    def test_concurrent_writes(self, tmp_db):
        """Multiple threads writing unique records should all succeed."""
        db, _ = tmp_db
        survey_id = 1
        errors = []
        station_ids = []
        lock = threading.Lock()

        def add_station(idx):
            try:
                sid = db.add_station(f"Station-{idx}", float(idx), float(idx), survey_id)
                with lock:
                    station_ids.append(sid)
            except Exception as exc:
                errors.append(exc)
            finally:
                db.close()

        threads = [threading.Thread(target=add_station, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == [], f"Thread errors: {errors}"
        assert len(station_ids) == 10


# ---------------------------------------------------------------------------
# CRUD — region / survey / station / individual
# ---------------------------------------------------------------------------

class TestCRUD:
    def test_add_region(self, tmp_db):
        db, _ = tmp_db
        rid = db.add_region("Test Region", "UTC")
        assert isinstance(rid, int)
        rows = db.select("region", row_cond=f"id={rid}")
        assert len(rows) == 1
        assert rows[0][1] == "Test Region"
        assert rows[0][2] == "UTC"

    def test_add_region_none_timezone(self, tmp_db):
        """Passing timezone=None should default to the system timezone."""
        db, _ = tmp_db
        rid = db.add_region("NoTZ Region", None)
        assert isinstance(rid, int)
        row = db.select("region", row_cond=f"id={rid}")[0]
        assert row[2] is not None  # timezone was set automatically

    def test_add_survey(self, tmp_db):
        db, _ = tmp_db
        rid = db.add_region("Survey Region", "UTC")
        sid = db.add_survey("My Survey", rid, 2020, 2025)
        assert isinstance(sid, int)
        rows = db.select("survey", row_cond=f"id={sid}")
        assert len(rows) == 1
        assert rows[0][1] == "My Survey"

    def test_add_station(self, tmp_db):
        db, _ = tmp_db
        survey_id = 1
        st_id = db.add_station("Station Alpha", 10.5, -73.2, survey_id)
        assert isinstance(st_id, int)
        rows = db.select("station", row_cond=f"id={st_id}")
        assert len(rows) == 1
        assert rows[0][1] == "Station Alpha"
        assert rows[0][2] == pytest.approx(10.5)
        assert rows[0][3] == pytest.approx(-73.2)

    def test_add_individual(self, tmp_db):
        db, _ = tmp_db
        iid = db.add_individual("Lion-42", "F")
        assert isinstance(iid, int)
        rows = db.select("individual", row_cond=f"id={iid}")
        assert len(rows) == 1
        name, sex, = rows[0][1], rows[0][2]
        assert name == "Lion-42"
        assert sex == "F"

    def test_add_media(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("S", 0, 0, 1)
        upload_id = db.add_upload("/img")
        mid = db.add_media(upload_id, "test.jpg", "sha" * 20, ".jpg",
                           "2024-06-01 10:00:00", station_id)
        assert isinstance(mid, int)
        rows = db.select("media", row_cond=f"id={mid}")
        assert len(rows) == 1
        assert rows[0][2] == "test.jpg"

    def test_add_media_duplicate_filepath_returns_error(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("S2", 0, 0, 1)
        upload_id = db.add_upload("/img")
        sha1 = "aaa" * 22
        sha2 = "bbb" * 22
        db.add_media(upload_id, "dup.jpg", sha1, ".jpg", "2024-01-01", station_id)
        result = db.add_media(upload_id, "dup.jpg", sha2, ".jpg", "2024-01-02", station_id)
        assert result == "duplicate_path"

    def test_add_media_duplicate_sha256_returns_error(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("S3", 0, 0, 1)
        upload_id = db.add_upload("/img")
        sha = "ccc" * 22
        db.add_media(upload_id, "original.jpg", sha, ".jpg", "2024-01-01", station_id)
        result = db.add_media(upload_id, "copy.jpg", sha, ".jpg", "2024-01-01", station_id)
        assert result == "duplicate_hash"

    def test_add_media_same_file_again_is_a_duplicate_hash(self, tmp_db):
        """sqlite reports the path constraint first, but this is the same file, not a new one at that path"""
        db, _ = tmp_db
        station_id = db.add_station("S4", 0, 0, 1)
        upload_id = db.add_upload("/img")
        sha = "eee" * 22
        db.add_media(upload_id, "again.jpg", sha, ".jpg", "2024-01-01", station_id)
        result = db.add_media(upload_id, "again.jpg", sha, ".jpg", "2024-01-01", station_id)
        assert result == "duplicate_hash"

    def test_add_media_other_integrity_error_is_logged(self, tmp_db, caplog):
        """A constraint failure other than a duplicate (here a missing station) returns None and logs"""
        db, _ = tmp_db
        upload_id = db.add_upload("/img")
        caplog.clear()
        result = db.add_media(upload_id, "orphan.jpg", "ddd" * 22, ".jpg", "2024-01-01", 99999)
        assert result is None
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert len(errors) == 1
        assert "orphan.jpg" in errors[0]

    def test_add_roi(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("S4", 0, 0, 1)
        upload_id = db.add_upload("/img")
        mid = db.add_media(upload_id, "roi.jpg", "ddd" * 22, ".jpg", "2024-01-01", station_id)
        rid = db.add_roi(mid, 0, 0.1, 0.2, 0.3, 0.4)
        assert isinstance(rid, int)
        rows = db.select("roi", row_cond=f"id={rid}")
        assert len(rows) == 1
        assert rows[0][1] == mid

    def test_add_roi_rounds_bbox(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("S5", 0, 0, 1)
        upload_id = db.add_upload("/img")
        mid = db.add_media(upload_id, "round.jpg", "eee" * 22, ".jpg", "2024-01-01", station_id)
        rid = db.add_roi(mid, 0, 0.123456789, 0.987654321, 0.5, 0.5)
        rows = db.select("roi", row_cond=f"id={rid}")
        assert rows[0][3] == pytest.approx(0.1235, abs=1e-4)

    def test_add_sequence(self, tmp_db):
        db, _ = tmp_db
        seq_id = db.add_sequence()
        assert isinstance(seq_id, int)

    def test_add_camera(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("CamStation", 0, 0, 1)
        cam_id = db.add_camera("Cam-01", station_id)
        assert isinstance(cam_id, int)
        rows = db.select("camera", row_cond=f"id={cam_id}")
        assert rows[0][1] == "Cam-01"

    def test_add_thumbnail(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("TmbStation", 0, 0, 1)
        upload_id = db.add_upload("/img")
        mid = db.add_media(upload_id, "thumb.jpg", "fff" * 22, ".jpg", "2024-01-01", station_id)
        tid = db.add_thumbnail("media", mid, "/thumbs/thumb_1.jpg")
        assert isinstance(tid, int)

    def test_add_thumbnail_duplicate_returns_error(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("TmbStation2", 0, 0, 1)
        upload_id = db.add_upload("/img")
        mid = db.add_media(upload_id, "thumb2.jpg", "ggg" * 22, ".jpg", "2024-01-01", station_id)
        db.add_thumbnail("media", mid, "/thumbs/t.jpg")
        result = db.add_thumbnail("media", mid, "/thumbs/t.jpg")
        assert result == "duplicate_error"


# ---------------------------------------------------------------------------
# Select / Edit / Delete / Count
# ---------------------------------------------------------------------------

class TestSelectEditDeleteCount:
    def test_select_all(self, populated_db):
        db, _, ids = populated_db
        rows = db.select("region")
        assert rows is not None
        assert len(rows) >= 1

    def test_select_with_row_cond(self, populated_db):
        db, _, ids = populated_db
        rows = db.select("region", row_cond=f"id={ids['region_id']}")
        assert len(rows) == 1

    def test_select_specific_columns(self, populated_db):
        db, _, ids = populated_db
        rows = db.select("region", columns="name")
        assert all(len(row) == 1 for row in rows)

    def test_count(self, populated_db):
        db, _, ids = populated_db
        assert db.count("media") == 1
        assert db.count("roi") == 1

    def test_edit_row(self, populated_db):
        db, _, ids = populated_db
        result = db.edit_row("individual", ids["individual_id"], {"sex": "F"})
        assert result is True
        row = db.select("individual", row_cond=f"id={ids['individual_id']}")[0]
        assert row[2] == "F"

    def test_edit_row_empty_update_is_noop(self, populated_db):
        db, _, ids = populated_db
        before = db.select("individual", row_cond=f"id={ids['individual_id']}")
        assert db.edit_row("individual", ids["individual_id"], {}) is True
        assert db.select("individual", row_cond=f"id={ids['individual_id']}") == before

    def test_batch_edit_skips_empty_updates(self, populated_db):
        db, _, ids = populated_db
        result = db.batch_edit("individual", {ids["individual_id"]: {"sex": "F"}, 99999: {}})
        assert result is True
        row = db.select("individual", row_cond=f"id={ids['individual_id']}")[0]
        assert row[2] == "F"

    def test_get_media_with_filepath_without_condition(self, populated_db):
        db, _, ids = populated_db
        rows, columns = db.get_media_with_filepath()
        assert len(rows) == 1
        assert "filepath" in columns

    def test_edit_row_sets_null(self, populated_db):
        db, _, ids = populated_db
        result = db.edit_row("individual", ids["individual_id"], {"sex": None}, allow_none=True)
        assert result is True

    def test_edit_row_sets_null_not_allowed(self, populated_db):
        db, _, ids = populated_db
        result = db.edit_row("individual", ids["individual_id"], {"sex": None})
        assert result is False

    def test_edit_row_value_with_apostrophe(self, populated_db):
        """Regression test: values containing quotes must not break/inject SQL."""
        db, _, ids = populated_db
        result = db.edit_row("individual", ids["individual_id"], {"name": "O'Brien"})
        assert result is True
        row = db.select("individual", row_cond=f"id={ids['individual_id']}")[0]
        assert row[1] == "O'Brien"

    def test_batch_edit_value_with_apostrophe(self, populated_db):
        """Regression test: batch_edit must also bind values instead of interpolating."""
        db, _, ids = populated_db
        result = db.batch_edit("individual", {ids["individual_id"]: {"name": "D'Angelo"}})
        assert result is True
        row = db.select("individual", row_cond=f"id={ids['individual_id']}")[0]
        assert row[1] == "D'Angelo"

    def test_delete(self, populated_db):
        db, _, ids = populated_db
        result = db.delete("individual", f"id={ids['individual_id']}")
        assert result is True
        rows = db.select("individual", row_cond=f"id={ids['individual_id']}")
        assert rows == []

    def test_clear(self, populated_db):
        db, _, ids = populated_db
        db.add_individual("ToBeCleared")
        result = db.clear("individual")
        assert result is True
        assert db.count("individual") == 0

    def test_run_user_sql(self, populated_db):
        db, _, ids = populated_db
        rows = db.run_user_sql("SELECT COUNT(*) FROM media;")
        assert rows is not None
        assert rows[0][0] == 1

    def test_select_join(self, populated_db):
        db, _, ids = populated_db
        rows, columns = db.select_join(
            "roi", "media", "roi.media_id = media.id",
            columns="roi.id, media.relative_path",
        )
        assert rows is not None
        assert len(rows) >= 1


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------

class TestEmbeddings:
    def _make_embedding(self, dim=128):
        vec = np.random.rand(dim).tolist()
        return vec

    def test_add_and_retrieve_embedding(self, populated_db):
        db, _, ids = populated_db
        emb = self._make_embedding()
        db.add_emb(ids["roi_id"], emb)

        result = db.collection.get(
            ids=[str(ids["roi_id"])], include=["embeddings"]
        )
        assert len(result["embeddings"]) == 1
        assert len(result["embeddings"][0]) == 128

    def test_add_batch_of_embeddings(self, tmp_db):
        """ReIDThread adds a batch at once: a list of roi ids and an array with one row each"""
        db, _ = tmp_db
        station_id = db.add_station("BatchStation", 0, 0, 1)
        upload_id = db.add_upload("/img")
        roi_ids = [db.add_roi(db.add_media(upload_id, f"b_{i}.jpg", f"batch_sha_{i}" * 6, ".jpg",
                                           "2024-01-01", station_id), 0, 0.1, 0.2, 0.3, 0.4)
                   for i in range(3)]
        embs = np.arange(3 * 8, dtype=np.float32).reshape(3, 8)

        db.add_emb([np.int64(r) for r in roi_ids], embs)

        result = db.collection.get(ids=[str(r) for r in roi_ids], include=["embeddings"])
        got = dict(zip(result["ids"], result["embeddings"]))
        assert np.allclose([got[str(r)] for r in roi_ids], embs, atol=1e-5)
        recorded = db.query("SELECT roi_id FROM roi_embedding ORDER BY roi_id")
        assert [row[0] for row in recorded] == roi_ids

    def test_delete_embedding(self, populated_db):
        db, _, ids = populated_db
        emb = self._make_embedding()
        db.add_emb(ids["roi_id"], emb)
        db.delete_emb(ids["roi_id"])

        result = db.collection.get(ids=[str(ids["roi_id"])], include=["embeddings"])
        assert len(result["embeddings"]) == 0

    def test_knn_returns_empty_for_nonexistent_id(self, populated_db):
        db, _, ids = populated_db
        result = db.knn(query_id=99999)
        assert result["ids"] == [[]]
        assert result["distances"] == [[]]

    def test_knn_returns_neighbors(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("KnnStation", 0, 0, 1)
        upload_id = db.add_upload("/img")

        roi_ids = []
        for i in range(5):
            mid = db.add_media(
                upload_id, f"knn_{i}.jpg", f"knn_sha_{i}" * 5, ".jpg",
                "2024-01-01", station_id,
            )
            rid = db.add_roi(mid, 0, 0.1, 0.2, 0.3, 0.4)
            roi_ids.append(rid)

        dim = 64
        emb = np.random.rand(dim).tolist()
        for rid in roi_ids:
            db.add_emb(rid, emb)

        result = db.knn(query_id=roi_ids[0], k=3)
        assert len(result["ids"][0]) > 0

    def test_batch_knn_matches_single_queries(self, tmp_db):
        """One chroma query for the sequence gives each roi what its own query would"""
        db, _ = tmp_db
        station_id = db.add_station("BatchStation", 0, 0, 1)
        upload_id = db.add_upload("/img")
        rng = np.random.default_rng(0)
        roi_ids = []
        for i in range(6):
            mid = db.add_media(upload_id, f"b_{i}.jpg", f"b_sha_{i}" * 6, ".jpg", "2024-01-01", station_id)
            rid = db.add_roi(mid, 0, 0.1, 0.2, 0.3, 0.4)
            db.add_emb(rid, rng.random(16))
            roi_ids.append(rid)
        # the last one has no embedding and is left out
        mid = db.add_media(upload_id, "b_none.jpg", "b_sha_none" * 6, ".jpg", "2024-01-01", station_id)
        no_emb = db.add_roi(mid, 0, 0.1, 0.2, 0.3, 0.4)

        result = db.batch_knn(roi_ids[:3] + [no_emb], k=3)

        assert set(result) == set(roi_ids[:3])
        for rid in roi_ids[:3]:
            single = db.knn(query_id=rid, k=3)
            assert result[rid][0] == [int(x) for x in single["ids"][0]]
            assert result[rid][1] == pytest.approx(single["distances"][0])

    def test_batch_knn_splits_queries_under_the_sql_limit(self, tmp_db):
        """With a large k each chroma call holds fewer rois, so it never binds too many variables"""
        from unittest.mock import patch
        db, _ = tmp_db
        station_id = db.add_station("SplitStation", 0, 0, 1)
        upload_id = db.add_upload("/img")
        rng = np.random.default_rng(1)
        roi_ids = []
        for i in range(5):
            mid = db.add_media(upload_id, f"sp_{i}.jpg", f"sp_sha_{i}" * 6, ".jpg", "2024-01-01", station_id)
            rid = db.add_roi(mid, 0, 0.1, 0.2, 0.3, 0.4)
            db.add_emb(rid, rng.random(16))
            roi_ids.append(rid)
        expected = db.batch_knn(roi_ids, k=3)
        # limit 8 with k=3: two rois per call
        with patch("matchypatchy.database.mpdb.CHROMA_MAX_SQL_VARIABLES", 8), \
             patch.object(db.collection, "query", wraps=db.collection.query) as query:
            assert db.batch_knn(roi_ids, k=3) == expected
        assert [len(c.kwargs["query_embeddings"]) for c in query.call_args_list] == [2, 2, 1]

    def test_batch_knn_without_embeddings_is_empty(self, populated_db):
        db, _, ids = populated_db
        assert db.batch_knn([99999]) == {}

    def test_calculate_similarity(self, tmp_db):
        db, _ = tmp_db
        station_id = db.add_station("SimStation", 0, 0, 1)
        upload_id = db.add_upload("/img")
        mid1 = db.add_media(upload_id, "s1.jpg", "sim_sha_1" * 7, ".jpg", "2024-01-01", station_id)
        mid2 = db.add_media(upload_id, "s2.jpg", "sim_sha_2" * 7, ".jpg", "2024-01-01", station_id)
        rid1 = db.add_roi(mid1, 0, 0.1, 0.2, 0.3, 0.4)
        rid2 = db.add_roi(mid2, 0, 0.1, 0.2, 0.3, 0.4)

        vec = np.ones(32).tolist()
        db.add_emb(rid1, vec)
        db.add_emb(rid2, vec)

        similarity = db.calculate_similarity(rid1, rid2)
        assert similarity is not None
        assert abs(similarity - 1.0) < 1e-4  # identical vectors → cosine sim ≈ 1

    def test_clear_emb(self, populated_db):
        db, _, ids = populated_db
        db.add_emb(ids["roi_id"], np.random.rand(64).tolist())
        db.clear_emb()
        result = db.collection.get(ids=[str(ids["roi_id"])], include=["embeddings"])
        assert len(result["embeddings"]) == 0


# ---------------------------------------------------------------------------
# Foreign key constraints / cascade behaviour
# ---------------------------------------------------------------------------

class TestForeignKeyConstraints:
    def test_delete_media_cascades_to_roi(self, populated_db):
        db, _, ids = populated_db
        db.delete("media", f"id={ids['media_id']}")
        rows = db.select("roi", row_cond=f"media_id={ids['media_id']}")
        assert rows == []

    def test_delete_station_cascades_to_media(self, populated_db):
        db, _, ids = populated_db
        db.delete("station", f"id={ids['station_id']}")
        rows = db.select("media", row_cond=f"station_id={ids['station_id']}")
        assert rows == []

    def test_delete_survey_cascades_to_station(self, populated_db):
        db, _, ids = populated_db
        db.delete("survey", f"id={ids['survey_id']}")
        rows = db.select("station", row_cond=f"survey_id={ids['survey_id']}")
        assert rows == []


# ---------------------------------------------------------------------------
# Export helpers
# ---------------------------------------------------------------------------

class TestExportHelpers:
    def test_all_media_returns_rows(self, populated_db):
        db, _, ids = populated_db
        rows, columns = db.all_media()
        assert rows is not None
        assert len(rows) >= 1
        assert "filepath" in columns or "id" in columns

    def test_all_media_with_row_cond(self, populated_db):
        db, _, ids = populated_db
        rows, _ = db.all_media(row_cond=f"roi.id={ids['roi_id']}")
        assert len(rows) == 1

    def test_export_data(self, populated_db):
        db, _, ids = populated_db
        df = db.export_data()
        assert df is not None
        assert not df.empty

    def test_export_data_mixed_timestamp_formats(self, tmp_db):
        """CSV import keeps timestamps as typed, export parses what it can and keeps the rest"""
        db, _ = tmp_db
        station_id = db.add_station("S", 0, 0, 1)
        upload_id = db.add_upload("/img")
        timestamps = ["2024-01-01 10:00:00", "2024:01:02 03:04:05", "dawn", None]
        for n, timestamp in enumerate(timestamps):
            mid = db.add_media(upload_id, f"{n}.jpg", f"ts_sha_{n}" * 8, ".jpg", timestamp, station_id)
            db.add_roi(mid, 0, 0.1, 0.1, 0.1, 0.1)

        df = db.export_data()

        assert [str(t) if t is not None else None for t in df.sort_values("relative_path")["timestamp"]] == [
            "2024-01-01 10:00:00", "2024-01-02 03:04:05", "dawn", None]

    def test_export_data_no_media_has_a_camera(self, tmp_db):
        """Cameras exist, but every media.camera_id is NULL"""
        db, _ = tmp_db
        station_id = db.add_station("S", 0, 0, 1)
        db.add_camera("Cam1", station_id)
        upload_id = db.add_upload("/img")
        mid = db.add_media(upload_id, "a.jpg", "nocam_sha" * 7, ".jpg", "2024-01-01 10:00:00", station_id)
        db.add_roi(mid, 0, 0.1, 0.1, 0.1, 0.1)

        df = db.export_data()

        assert df["camera_id"].tolist() == [None]
        assert df["camera_name"].tolist() == [None]

    def test_retrieve_key(self, tmp_db):
        db, _ = tmp_db
        version, mpkey, chromakey = db.retrieve_key()
        assert mpkey == chromakey
        assert mpkey == db.key

    def test_stations_join(self, populated_db):
        db, _, ids = populated_db
        rows, columns = db.stations()
        assert rows is not None
        assert len(rows) >= 1


class TestParameterisedQueries:
    """Values are bound as parameters, so text with quotes needs no escaping"""

    def test_query_binds_params(self, tmp_db):
        db, _ = tmp_db
        db.add_individual("O'Brien", None)
        assert db.query("SELECT name FROM individual WHERE name=?", ("O'Brien",)) == [("O'Brien",)]

    def test_query_failure_returns_none(self, tmp_db, caplog):
        db, _ = tmp_db
        assert db.query("SELECT nope FROM individual") is None
        assert [r.levelname for r in caplog.records] == ["ERROR"]

    def test_select_binds_params(self, tmp_db):
        db, _ = tmp_db
        iid = db.add_individual("O'Brien", None)
        assert db.select("individual", "id", row_cond="name=?", params=("O'Brien",)) == [(iid,)]

    def test_select_join_binds_params(self, tmp_db):
        db, _ = tmp_db
        station = db.add_station("St. Mary's", None, None, 1)
        db.add_station("Other", None, None, 1)
        rows, _ = db.select_join("station", "survey", "station.survey_id = survey.id",
                                 columns="station.id", row_cond="station.name=?", params=("St. Mary's",))
        assert rows == [(station,)]

    def test_stations_binds_params(self, tmp_db):
        db, _ = tmp_db
        station = db.add_station("St. Mary's", None, None, 1)
        db.add_station("Other", None, None, 1)
        rows, _ = db.stations(row_cond="station.name=?", params=("St. Mary's",))
        assert [row[0] for row in rows] == [station]

    def test_media_helpers_bind_params(self, tmp_db):
        db, _ = tmp_db
        station = db.add_station("S", None, None, 1)
        upload = db.add_upload("/a")
        mid = db.add_media(upload, "o'brien.jpg", "h1", ".jpg", "2024-01-01 10:00:00", station)
        other = db.add_media(upload, "other.jpg", "h2", ".jpg", "2024-01-01 10:00:00", station)
        rid = db.add_roi(mid, 0, 0.1, 0.1, 0.1, 0.1)
        db.add_roi(other, 0, 0.1, 0.1, 0.1, 0.1)

        rows, columns = db.get_media_with_filepath(row_cond="m.relative_path=?", params=("o'brien.jpg",))
        assert [row[columns.index("id")] for row in rows] == [mid]
        rows, columns = db.all_media(row_cond="relative_path=?", params=("o'brien.jpg",))
        assert [row[columns.index("id")] for row in rows] == [rid]

    def test_delete_binds_params(self, tmp_db):
        db, _ = tmp_db
        keep = db.add_individual("Keep", None)
        db.add_individual("O'Brien", None)
        assert db.delete("individual", "name=?", ("O'Brien",)) is True
        assert db.select("individual", "id") == [(keep,)]

    def test_delete_with_params_removes_cascaded_embeddings(self, tmp_db):
        db, _ = tmp_db
        station = db.add_station("St. Mary's", None, None, 1)
        mid = db.add_media(db.add_upload("/a"), "x.jpg", "h1", ".jpg", "2024-01-01 10:00:00", station)
        rid = db.add_roi(mid, 0, 0.1, 0.1, 0.1, 0.1)
        db.add_emb(rid, [0.1, 0.2, 0.3])
        assert db.delete("station", "name=?", ("St. Mary's",)) is True
        assert db.count("roi") == 0
        assert db.collection.get(ids=[str(rid)])["ids"] == []

    def test_numpy_values_bind_as_numbers(self, tmp_db):
        """Ids read from a DataFrame are numpy ints; bound as blobs they would match nothing"""
        db, _ = tmp_db
        iid = db.add_individual("A", None)
        assert db.query("SELECT name FROM individual WHERE id=?", (np.int64(iid),)) == [("A",)]
        assert db.edit_row("individual", iid, {"name": "B"}) is True
        rid_station = db.add_station("S", np.float64(1.5), None, np.int64(1))
        assert db.query("SELECT survey_id, typeof(survey_id), lat FROM station WHERE id=?", (rid_station,)) == [(1, "integer", 1.5)]
