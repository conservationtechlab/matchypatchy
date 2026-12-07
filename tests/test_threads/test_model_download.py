"""
Model download helpers and the model download dialog's bookkeeping
"""
from unittest.mock import MagicMock, patch

MODELS_MOD = "matchypatchy.models"
MODELS = {"MiewID": {"kind": "reid", "files": ["miew.onnx", "miew.onnx.data"], "urls": ["u1", "u2"]},
          "MD": {"kind": "detector", "files": "md.pt", "urls": "u3"}}


class TestGetPath:
    def _get(self, ml_dir, key):
        from matchypatchy.models import get_path
        with patch(f"{MODELS_MOD}.load_model", return_value=MODELS):
            return get_path(ml_dir, key)

    def test_interrupted_download_is_not_available(self, tmp_path):
        """Only the .onnx of a two-file model: not usable"""
        (tmp_path / "miew.onnx").write_bytes(b"x")
        assert self._get(tmp_path, "MiewID") is None

    def test_all_files_present(self, tmp_path):
        (tmp_path / "miew.onnx").write_bytes(b"x")
        (tmp_path / "miew.onnx.data").write_bytes(b"x")
        assert self._get(tmp_path, "MiewID") == tmp_path / "miew.onnx"

    def test_single_file_given_as_string(self, tmp_path):
        (tmp_path / "md.pt").write_bytes(b"x")
        assert self._get(tmp_path, "MD") == tmp_path / "md.pt"

    def test_no_key(self, tmp_path):
        assert self._get(tmp_path, None) is None


    def test_model_this_release_no_longer_lists(self, tmp_path):
        """A project's saved model can be one models.yml dropped or limited to other releases"""
        assert self._get(tmp_path, "Gone") is None


def _model(**fields):
    return {"kind": "detector", "files": ["m.onnx"], "urls": ["u"], **fields}


def _yml(version, schema=1, **models):
    import yaml
    return yaml.safe_dump({"SCHEMA": schema, "VERSION": version, "MODELS": models})


class TestModelsYml:
    """Which models.yml is used, which models it lists for this release, and when Box's copy is saved"""

    def _files(self, tmp_path, bundled, downloaded):
        (tmp_path / "bundled").mkdir()
        (tmp_path / "user").mkdir()
        for folder, text in (("bundled", bundled), ("user", downloaded)):
            if text is not None:
                (tmp_path / folder / "models.yml").write_text(text)
        return (patch(f"{MODELS_MOD}.asset_path", return_value=tmp_path / "bundled" / "models.yml"),
                patch(f"{MODELS_MOD}.user_data_dir", return_value=tmp_path / "user"),
                patch(f"{MODELS_MOD}.__version__", "1.2.0"))

    def _load(self, tmp_path, bundled, downloaded=None):
        """Models listed for release 1.2.0"""
        from matchypatchy.models import load_yml
        asset, user, release = self._files(tmp_path, bundled, downloaded)
        with asset, user, release:
            return sorted(load_yml()["MODELS"])

    def _update(self, tmp_path, bundled, downloaded, remote):
        """update_model_yml's result with Box serving remote, then the models listed"""
        from matchypatchy.models import load_yml, update_model_yml
        asset, user, release = self._files(tmp_path, bundled, downloaded)
        with asset, user, release, patch(f"{MODELS_MOD}.httpx.get", return_value=MagicMock(content=remote.encode())):
            return update_model_yml(), sorted(load_yml()["MODELS"])

    # which copy is used
    def test_downloaded_copy_with_same_or_higher_version_is_used(self, tmp_path):
        assert self._load(tmp_path, _yml(2, old=_model()), _yml(3, new=_model())) == ["new"]

    def test_downloaded_copy_older_than_bundled_is_ignored(self, tmp_path):
        """A copy downloaded before updating MatchyPatchy doesn't replace the newer bundled one"""
        assert self._load(tmp_path, _yml(3, bundled=_model()), _yml(2, old=_model())) == ["bundled"]

    def test_downloaded_copy_with_other_schema_is_ignored(self, tmp_path):
        assert self._load(tmp_path, _yml(1, bundled=_model()), _yml(5, schema=2, other=_model())) == ["bundled"]

    def test_invalid_downloaded_copy_falls_back_to_bundled(self, tmp_path):
        assert self._load(tmp_path, _yml(1, bundled=_model()), "- not\n- a mapping\n") == ["bundled"]

    # which models are listed for this release
    def test_models_outside_this_release_are_not_listed(self, tmp_path):
        assert self._load(tmp_path, _yml(1,
                                         any=_model(),
                                         from_now=_model(min_matchypatchy="1.2.0"),
                                         until_now=_model(max_matchypatchy="1.2.0"),
                                         later=_model(min_matchypatchy="1.3.0"),
                                         retired=_model(max_matchypatchy="1.1.9"))) == ["any", "from_now", "until_now"]

    def test_versions_compare_as_numbers_not_text(self, tmp_path):
        """1.10.0 is after 1.2.0, though "1.10.0" < "1.2.0" as text"""
        assert self._load(tmp_path, _yml(1, later=_model(min_matchypatchy="1.10.0"))) == []

    def test_model_with_unreadable_version_is_not_listed(self, tmp_path):
        assert self._load(tmp_path, _yml(1, odd=_model(min_matchypatchy="soon"), ok=_model())) == ["ok"]

    # when Box's copy is saved
    def test_higher_box_version_is_saved(self, tmp_path):
        assert self._update(tmp_path, _yml(1, bundled=_model()), None, _yml(2, box=_model())) == (True, ["box"])

    def test_same_box_version_is_not_saved(self, tmp_path):
        """An edit on Box without a VERSION bump isn't picked up"""
        assert self._update(tmp_path, _yml(1, bundled=_model()), _yml(2, saved=_model()),
                            _yml(2, box=_model())) == (False, ["saved"])

    def test_box_copy_with_other_schema_is_not_saved(self, tmp_path):
        assert self._update(tmp_path, _yml(1, bundled=_model()), None,
                            _yml(9, schema=2, box=_model())) == (False, ["bundled"])


class TestModelKinds:
    YML = {"MODELS": {"MD": {"kind": "detector"}, "MiewID": {"kind": "reid"},
                      "Jaguar": {"kind": "viewpoint"}, "Odd": {}}}

    def test_options_lists_downloaded_models_of_a_kind_in_file_order(self):
        from matchypatchy.gui.dialogs.popup_ml import MLOptionsPopup
        popup = MagicMock(ml_cfg=self.YML, available_models={"MD": "p", "MiewID": "p"})
        assert MLOptionsPopup.get_subset(popup, "detector") == ["MD"]
        assert MLOptionsPopup.get_subset(popup, "reid") == ["MiewID"]
        assert MLOptionsPopup.get_subset(popup, "viewpoint") == []

    def test_is_valid_reid_model(self):
        from matchypatchy.models import is_valid_reid_model
        with patch(f"{MODELS_MOD}.load_model", return_value=self.YML["MODELS"]):
            assert is_valid_reid_model("MiewID")
            assert not is_valid_reid_model("MD")
            assert not is_valid_reid_model("unknown")


def _popup(pending=(), available=(), checked=()):
    popup = MagicMock()
    popup.models = list(MODELS)
    # the dialog keeps {model key: QCheckBox}
    popup.checkboxes = {k: MagicMock() for k in MODELS}
    for k, checkbox in popup.checkboxes.items():
        checkbox.isChecked.return_value = k in checked
    popup.pending = set(pending)
    popup.available_models = {k: f"/{k}" for k in available}
    return popup


class TestDownloadPopup:
    def test_ticking_skips_downloaded_and_queued_models(self):
        from matchypatchy.gui.dialogs.popup_ml import MLDownloadPopup
        popup = _popup(pending={"MiewID"}, checked=MODELS)
        MLDownloadPopup.toggle_checkbox(popup)
        popup.download_ml.assert_called_once_with({"MD"})

    def test_progress_stays_while_other_models_are_pending(self):
        from matchypatchy.gui.dialogs.popup_ml import MLDownloadPopup
        popup = _popup(pending={"MiewID", "MD"})
        MLDownloadPopup.on_download_result(popup, "MiewID", True, "Download Complete")
        assert popup.pending == {"MD"}
        popup.progress_bar.hide.assert_not_called()
        popup.enable_close.assert_not_called()

    def test_last_result_finishes(self):
        from matchypatchy.gui.dialogs.popup_ml import MLDownloadPopup
        popup = _popup(pending={"MD"})
        MLDownloadPopup.on_download_result(popup, "MD", True, "Download Complete")
        popup.progress_bar.hide.assert_called_once()
        popup.enable_close.assert_called_once()
        popup.discover_models.assert_called()

    def test_failed_download_can_be_retried(self):
        from matchypatchy.gui.dialogs.popup_ml import MLDownloadPopup
        popup = _popup(pending={"MD"})
        MLDownloadPopup.on_download_result(popup, "MD", False, "Network error")
        checkbox = popup.checkboxes["MD"]
        checkbox.setChecked.assert_called_once_with(False)
        popup.warning_label.setText.assert_called_once_with("MD: Network error")
