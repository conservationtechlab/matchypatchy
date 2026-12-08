"""
Unit tests for matchypatchy.gui.display_media.DisplayMedia

Tests focus on pure-Python helper/logic methods that do not require a
real Qt display server. Qt widgets are stubbed out by conftest.py.
"""
from types import SimpleNamespace

import pandas as pd
import pytest
from unittest.mock import MagicMock, patch


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_display_media():
    """Return a minimally-configured DisplayMedia instance (no real Qt)."""
    from matchypatchy.gui.display_media import DisplayMedia

    parent = MagicMock()
    parent.mpDB = MagicMock()
    parent.cfg = MagicMock()
    parent._set_base_view = MagicMock()
    parent._set_compare_view = MagicMock()
    parent._set_manual_view = MagicMock()

    # Mock Qt components
    with patch("matchypatchy.gui.display_media.QVBoxLayout"), \
         patch("matchypatchy.gui.display_media.QHBoxLayout"), \
         patch("matchypatchy.gui.display_media.QPushButton"), \
         patch("matchypatchy.gui.display_media.QLabel"), \
         patch("matchypatchy.gui.display_media.QComboBox"), \
         patch("matchypatchy.gui.display_media.QTableView"), \
         patch("matchypatchy.gui.display_media.QHeaderView"), \
         patch("matchypatchy.gui.display_media.FilterBar"), \
         patch("matchypatchy.gui.display_media.StandardButton"), \
         patch("matchypatchy.gui.display_media.VerticalSeparator"), \
         patch("matchypatchy.gui.display_media.MediaTable"), \
         patch("matchypatchy.gui.display_media.load_model", 
               return_value={"None": "None", "0": "Left", "1": "Any", "2": "Right"}):

        dm = DisplayMedia.__new__(DisplayMedia)
        dm.parent = parent
        dm.project = SimpleNamespace(db=parent.mpDB, cfg=parent.cfg, changed=MagicMock())
        dm.VIEWPOINTS = {"None": "None", "0": "Left", "1": "Any", "2": "Right"}
        dm.data_type = 1  # ROI mode
        dm.valid_stations = {1: "S1", 2: "S2"}
        dm._data_raw = pd.DataFrame()
        dm._data_filtered = pd.DataFrame()
        dm.edit_stack = []
        dm.progress = None
        dm._load_id = 0
        dm._loaders = []
        dm._save_failed = 0

        # Mock widgets
        dm.filterbar = MagicMock()
        dm.filterbar.get_filters.return_value = {
            "active_region": (0,),
            "active_survey": (0,),
            "active_station": (0,),
            "active_viewpoint": (0,),
            "active_individual": (0,),
            "unidentified_only": False,
            "favorites_only": False,
            "no_roi_mids": False,
            "media_ids": False,
        }
        dm.filterbar.get_valid_stations.return_value = {1: "S1", 2: "S2"}
        dm.filters = dm.filterbar.get_filters()

        dm.media_table = MagicMock()
        dm.media_table._data_filtered = pd.DataFrame()
        dm.media_table.rowCount.return_value = 0
        dm.media_table.selectedRows.return_value = []

        dm.show_type = MagicMock()
        dm.button_save = MagicMock()
        dm.button_undo = MagicMock()
        dm.button_edit = MagicMock()
        dm.button_duplicate = MagicMock()
        dm.button_delete = MagicMock()
        dm.button_select = MagicMock()
        dm.count_label = MagicMock()
        dm.view = MagicMock()
        dm.button_back = MagicMock()
        dm._back_to_no_roi = False

        dm.SAVE_STYLE = " QPushButton { background-color: #2a3e5e; color: white; }"

        # Mock methods
        dm.show_progress = MagicMock()
        dm.update_prompt = MagicMock()
        dm.set_progress_max = MagicMock()
        dm.update_progress = MagicMock()
        dm.close_progress = MagicMock()
        dm.home = MagicMock()
        dm.handle_data_loaded = MagicMock()
        dm.refresh_table = MagicMock()
        dm.apply_edits = MagicMock()
        dm.filter_data = MagicMock()

    return dm


def _sample_roi_data():
    """Create sample ROI data for testing."""
    return pd.DataFrame({
        "id": [10, 11, 12],
        "media_id": [1, 1, 2],
        "station_id": [1, 1, 2],
        "individual_id": [100, 100, None],
        "viewpoint": [0, 1, None],
        "reviewed": [1, 0, 0],
        "favorite": [0, 1, 0],
        "comment": ["", "", ""],
        "select": [0, 0, 0],
        "sex": ["M", "F", None],
        "timestamp": ["2024-01-01", "2024-01-01", "2024-01-02"],
        "filepath": ["a.jpg", "b.jpg", "c.jpg"],
        "ext": [".jpg", ".jpg", ".jpg"],
        "thumbnail_path": ["a.jpg", "b.jpg", "c.jpg"],
    })


# ---------------------------------------------------------------------------
# TestLoadTable
# ---------------------------------------------------------------------------

class TestLoadTable:
    def test_load_table_no_media(self):
        """load_table returns False when no media in database."""
        dm = _make_display_media()
        dm.mpDB.count.side_effect = lambda tbl: 0
        
        # Create a proper mock progress dialog with rejected signal
        mock_progress = MagicMock()
        mock_progress.exec.return_value = True
        mock_progress.rejected = MagicMock()
        dm.progress = mock_progress
        
        result = dm.load_table()
        
        assert result is False
        dm.home.assert_called_once()

    def test_load_table_has_media(self):
        """load_table returns True when media exists."""
        dm = _make_display_media()
        dm.mpDB.count.side_effect = lambda tbl: (5 if tbl == "media" else 3)
        
        # Create a proper mock progress dialog with rejected signal
        mock_progress = MagicMock()
        mock_progress.rejected = MagicMock()
        dm.progress = mock_progress
        
        with patch("matchypatchy.gui.display_media.FetchTableThread") as mock_thread:
            with patch("matchypatchy.gui.display_media.fetch_individual", return_value=pd.DataFrame()):
                mock_instance = MagicMock()
                mock_thread.return_value = mock_instance
                result = dm.load_table()
        
        assert result is True
        mock_instance.start.assert_called_once()

    def test_load_table_no_rois_defaults_to_media(self):
        """When ROI mode is selected but no ROIs exist, default to media mode."""
        dm = _make_display_media()
        dm.data_type = 1
        dm.mpDB.count.side_effect = lambda tbl: (5 if tbl == "media" else 0)
        
        # Create a proper mock progress dialog with rejected signal
        mock_progress = MagicMock()
        mock_progress.rejected = MagicMock()
        dm.progress = mock_progress
        
        with patch("matchypatchy.gui.display_media.FetchTableThread") as mock_thread:
            with patch("matchypatchy.gui.display_media.fetch_individual", return_value=pd.DataFrame()):
                mock_instance = MagicMock()
                mock_thread.return_value = mock_instance
                result = dm.load_table()
        
        assert dm.data_type == 0
        assert result is True


# ---------------------------------------------------------------------------
# TestToggleFilterbarDatatype
# ---------------------------------------------------------------------------

class TestToggleFilterbarDatatype:
    def test_roi_mode_shows_roi_filters(self):
        """In ROI mode, show ROI-specific filters."""
        dm = _make_display_media()
        dm.data_type = 1
        dm.toggle_filterbar_datatype()
        
        dm.filterbar.individual_visible.assert_called_with(True)
        dm.filterbar.unidentified_visible.assert_called_with(True)
        dm.filterbar.favorites_visible.assert_called_with(True)
        dm.filterbar.viewpoint_visible.assert_called_with(True)
        dm.filterbar.no_roi_visible.assert_called_with(False)

    def test_media_mode_hides_roi_filters(self):
        """In media mode, hide ROI-specific filters."""
        dm = _make_display_media()
        dm.data_type = 0
        dm.toggle_filterbar_datatype()
        
        dm.filterbar.individual_visible.assert_called_with(False)
        dm.filterbar.unidentified_visible.assert_called_with(False)
        dm.filterbar.favorites_visible.assert_called_with(False)
        dm.filterbar.viewpoint_visible.assert_called_with(False)
        dm.filterbar.no_roi_visible.assert_called_with(True)


# ---------------------------------------------------------------------------
# TestUpdateCountLabel
# ---------------------------------------------------------------------------

class TestUpdateCountLabel:
    def test_count_label_total(self):
        """update_count_label displays total count."""
        dm = _make_display_media()
        dm.media_table.rowCount.return_value = 5
        dm.update_count_label()
        dm.count_label.setText.assert_called_with("Total Media: 5")

    def test_count_label_selected(self):
        """update_count_label_selected displays selection count."""
        dm = _make_display_media()
        dm.media_table.selectedRows.return_value = [0, 2, 4]
        dm.media_table.rowCount.return_value = 10
        dm.update_count_label()
        dm.count_label.setText.assert_called_with("Selected: 3 / 10")


# ---------------------------------------------------------------------------
# TestCheckUndoButton
# ---------------------------------------------------------------------------

class TestCheckUndoButton:
    def test_undo_enabled_when_stack_nonempty(self):
        """Undo button enabled when edit stack has items."""
        dm = _make_display_media()
        dm.edit_stack = [MagicMock()]
        dm.check_undo_button()
        dm.button_undo.setEnabled.assert_called_with(True)
        dm.button_save.setStyleSheet.assert_called_with(dm.SAVE_STYLE)

    def test_undo_disabled_when_stack_empty(self):
        """Undo button disabled when edit stack is empty."""
        dm = _make_display_media()
        dm.edit_stack = []
        dm.check_undo_button()
        dm.button_undo.setEnabled.assert_called_with(False)
        dm.button_save.setStyleSheet.assert_called_with("")


# ---------------------------------------------------------------------------
# TestHandleSelectionChange
# ---------------------------------------------------------------------------

class TestHandleSelectionChange:
    def test_buttons_enabled_with_selection(self):
        """Edit/Delete buttons enabled when rows selected."""
        dm = _make_display_media()
        dm.media_table.selectedRows.return_value = [0, 1]
        dm.handle_selection_change()
        dm.button_edit.setEnabled.assert_called_with(True)
        dm.button_delete.setEnabled.assert_called_with(True)

    def test_buttons_disabled_without_selection(self):
        """Edit/Delete buttons disabled when no rows selected."""
        dm = _make_display_media()
        dm.media_table.selectedRows.return_value = []
        dm.handle_selection_change()
        dm.button_edit.setEnabled.assert_called_with(False)
        dm.button_delete.setEnabled.assert_called_with(False)


# ---------------------------------------------------------------------------
# TestUndoEdit
# ---------------------------------------------------------------------------

class TestUndoEdit:
    def test_undo_pops_from_stack_and_refreshes(self):
        """undo() pops from edit stack and refreshes table."""
        dm = _make_display_media()
        dm._data_raw = _sample_roi_data()
        dm._data_filtered = _sample_roi_data()
        
        from matchypatchy.database.media import EditObject
        edit = EditObject(rid=10, mid=1, reference="reviewed",
                         previous_value=1, new_value=0)
        dm.edit_stack = [edit]
        dm._data_filtered.loc[0, "reviewed"] = 0

        dm.undo()

        # Verify edit was popped from stack
        assert len(dm.edit_stack) == 0
        # Verify refresh_table was called (it's a mock)
        dm.refresh_table.assert_called_once()


# ---------------------------------------------------------------------------
# Viewpoint filter
# ---------------------------------------------------------------------------

class TestViewpointFilter:
    """models.yml labels stored viewpoints '0': Left, '1': Right"""

    @pytest.fixture(autouse=True)
    def _labels(self):
        with patch("matchypatchy.models.load_model",
                   return_value={"Any": "Any", "None": "None", "0": "Left", "1": "Right"}):
            yield

    def _filter(self, viewpoint):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.mpDB.select.return_value = []
        dm._data_filtered = pd.DataFrame({"id": [10, 11, 12], "station_id": [1, 1, 1],
                                          "viewpoint": [0, 1, None], "individual_id": [None] * 3,
                                          "favorite": [0, 0, 0]})
        dm.filters = dict(dm.filters, active_viewpoint=viewpoint)
        DisplayMedia.filter_data(dm)  # the helper mocks filter_data
        return dm._data_filtered["id"].tolist()

    def test_left_shows_left_labelled_rois(self):
        assert self._filter((1, "Left")) == [10]

    def test_right_shows_right_labelled_rois(self):
        assert self._filter((2, "Right")) == [11]

    def test_no_viewpoint_filter(self):
        assert self._filter((0, "Viewpoint")) == [10, 11, 12]


# ---------------------------------------------------------------------------
# Selection across refresh
# ---------------------------------------------------------------------------

class TestSelectionAcrossRefresh:
    def test_refresh_passes_selected_ids(self):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.media_table.selectedIds.return_value = [11]
        dm._apply_sort = MagicMock()
        DisplayMedia.refresh_table(dm)
        assert dm.media_table.receiveData.call_args.kwargs["selected_ids"] == [11]


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------

def _edit(rid, mid, reference, new_value):
    from matchypatchy.database.media import EditObject
    return EditObject(rid=rid, mid=mid, reference=reference, previous_value=None, new_value=new_value)

class TestMissingMedia:
    """The edit popup is not opened for media files that cannot be found"""

    @pytest.fixture(autouse=True)
    def setup(self, tmp_path):
        self.dm = _make_display_media()
        self.dm.data_type = 0
        self.dm.refresh_table = MagicMock()
        self.dm.check_undo_button = MagicMock()
        self.found = tmp_path / "a.jpg"
        self.found.touch()
        self.gone = str(tmp_path / "gone.jpg")

    def _edit(self, filepaths):
        self.dm.media_table._data_filtered = pd.DataFrame({"id": range(len(filepaths)),
                                                           "filepath": filepaths,
                                                           "ext": ".jpg"})
        self.dm.media_table.selectedRows.return_value = list(range(len(filepaths)))
        with patch("matchypatchy.gui.display_media.AlertPopup") as alert, \
             patch("matchypatchy.gui.display_media.MediaEditPopup") as popup:
            popup.return_value.exec.return_value = False
            popup.return_value.roi_updated = False
            self.dm.edit_row_multiple()
        return alert, popup

    def test_missing_file_warns_instead_of_opening(self):
        alert, popup = self._edit([str(self.found), self.gone])
        popup.assert_not_called()
        prompt = alert.call_args.kwargs["prompt"]
        assert self.gone in prompt and "Edit > Configuration" in prompt

    def test_existing_files_open_popup(self):
        alert, popup = self._edit([str(self.found)])
        alert.assert_not_called()
        popup.assert_called_once()

    def test_single_row_missing_file_warns(self):
        self.dm.media_table._data_filtered = pd.DataFrame({"id": [0], "filepath": [self.gone], "ext": ".jpg"})
        with patch("matchypatchy.gui.display_media.AlertPopup") as alert, \
             patch("matchypatchy.gui.display_media.MediaEditPopup") as popup:
            self.dm.edit_row(0)
        popup.assert_not_called()
        alert.assert_called_once()



class TestSave:
    def _save(self, edits, data_type=1, edit_ok=True):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.data_type = data_type
        dm._data_raw = _sample_roi_data()          # ids 10, 11 -> individual 100; 12 none
        dm._data_filtered = dm._data_raw.iloc[[2]]  # 10 and 11 hidden by a filter
        dm.edit_stack = list(edits)
        dm.show_alert, dm.set_progress_max = MagicMock(), MagicMock()
        # a failed batch falls back to edit_row, which fails the same way
        dm.mpDB.batch_edit.return_value = edit_ok
        dm.mpDB.edit_row.return_value = edit_ok
        DisplayMedia.save(dm)
        return dm

    def test_clearing_a_value_is_saved(self):
        """Setting a name to Unknown or viewpoint to None stores NULL instead of being refused"""
        dm = self._save([_edit(10, 1, "individual_id", None), _edit(10, 1, "viewpoint", None)])
        # Unknown also unreviews the roi
        dm.mpDB.batch_edit.assert_called_once_with(
            "roi", {10: {"individual_id": None, "reviewed": 0, "viewpoint": None}}, allow_none=True)
        assert dm.edit_stack == []

    def test_media_columns_use_media_id(self):
        dm = self._save([_edit(10, 1, "comment", "")])
        dm.mpDB.batch_edit.assert_called_once_with("media", {1: {"comment": ""}}, allow_none=True)

    def test_media_view_edits_media(self):
        dm = self._save([_edit(None, 2, "external_id", "x")], data_type=0)
        dm.mpDB.batch_edit.assert_called_once_with("media", {2: {"external_id": "x"}}, allow_none=True)

    def test_sex_for_roi_hidden_by_filter(self):
        dm = self._save([_edit(10, 1, "sex", "F")])
        dm.mpDB.batch_edit.assert_called_once_with("individual", {100: {"sex": "F"}}, allow_none=True)

    def test_sex_follows_name_change_in_same_save(self):
        dm = self._save([_edit(12, 2, "individual_id", 7), _edit(12, 2, "sex", "M")])
        dm.mpDB.batch_edit.assert_any_call("individual", {7: {"sex": "M"}}, allow_none=True)

    def test_row_without_roi_id_is_skipped(self):
        dm = self._save([_edit(pd.NA, 1, "viewpoint", 1)])
        dm.mpDB.batch_edit.assert_not_called()

    def test_failed_edits_are_kept_for_the_popup(self):
        edit = _edit(10, 1, "viewpoint", 1)
        dm = self._save([edit], edit_ok=False)
        assert dm.edit_stack == [edit]
        assert dm._save_failed == 1

    def test_shows_saving_popup(self):
        dm = self._save([_edit(10, 1, "viewpoint", 1)])
        dm.show_alert.assert_called_once_with("Saving 1 change(s)...")

    def test_reloads_after_saving(self):
        dm = self._save([_edit(10, 1, "viewpoint", 1)])
        dm.refresh_table.assert_called_once_with(reload=True)


class TestLoaderDone:
    def _done(self, failed, load_id=3):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm._load_id, dm._save_failed = 3, failed
        box = dm.alert_box = MagicMock()
        dm.close_alert = MagicMock()
        DisplayMedia._loader_done(dm, load_id)
        return dm, box

    def test_closes_popup_after_a_clean_save(self):
        dm, _ = self._done(0)
        dm.close_alert.assert_called_once()

    def test_failed_save_reported_in_the_same_popup(self):
        dm, box = self._done(2)
        box.update_prompt.assert_called_once_with("2 change(s) could not be saved, see the log for details.")
        box.allow_ok.assert_called_once()
        dm.close_alert.assert_not_called()
        assert dm.alert_box is None and dm._save_failed == 0

    def test_superseded_load_leaves_popup(self):
        dm, box = self._done(2, load_id=2)
        dm.close_alert.assert_not_called()
        box.update_prompt.assert_not_called()


class TestApplyEdits:
    def _apply(self, edits, data_type=1):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.data_type = data_type
        dm._data_raw = pd.DataFrame({"id": [10, 11, 12], "comment": ["a", None, "b"],
                                     "viewpoint": [0.0, 1.0, None],
                                     "individual_id": pd.Series([5, None, 7], dtype=object)})
        dm.edit_stack = list(edits)
        DisplayMedia.apply_edits(dm)
        return dm._data_filtered

    def test_last_edit_of_a_field_wins(self):
        data = self._apply([_edit(10, 1, "comment", "x"), _edit(10, 1, "comment", "y")])
        assert data["comment"].tolist() == ["y", None, "b"]

    def test_none_stays_none_and_numbers_keep_dtype(self):
        data = self._apply([_edit(10, 1, "individual_id", None), _edit(11, 1, "individual_id", 9),
                            _edit(12, 2, "viewpoint", 1)])
        assert data["individual_id"].tolist() == [None, 9, 7]
        assert data["viewpoint"].dtype == float and data["viewpoint"].tolist()[2] == 1.0

    def test_media_view_uses_media_id(self):
        data = self._apply([_edit(None, 11, "comment", "m")], data_type=0)
        assert data["comment"].tolist() == ["a", "m", "b"]


class TestUndoButtonState:
    def test_undo_last_edit_updates_buttons(self):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.edit_stack = [_edit(10, 1, "viewpoint", 1)]
        DisplayMedia.undo(dm)
        dm.button_undo.setEnabled.assert_called_with(False)


class TestProjectChanged:
    def test_switching_project_drops_edits(self):
        dm = _make_display_media()
        dm.edit_stack = [_edit(10, 1, "viewpoint", 1)]
        dm.drop_edits()
        assert dm.edit_stack == []
        dm.button_undo.setEnabled.assert_called_with(False)

    def test_reads_the_open_project(self):
        """mpDB and cfg follow the project instead of a copy taken at startup"""
        dm = _make_display_media()
        db, cfg = MagicMock(), MagicMock()
        dm.project.db, dm.project.cfg = db, cfg
        assert dm.mpDB is db
        assert dm.cfg is cfg


class TestCompareSelection:
    def test_compare_uses_ticked_rows(self):
        """Compare sends the rois ticked in the Select column, not the highlighted rows"""
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.media_table._data_filtered = _sample_roi_data()
        dm.media_table.selectedIds.return_value = [10, 12]
        dm.view.selectionModel.return_value.selectedRows.return_value = []  # nothing highlighted
        with patch("matchypatchy.gui.display_media.AlertPopup") as popup, \
             patch("matchypatchy.gui.display_media.QDialog") as qdialog:
            popup.return_value.exec.return_value = qdialog.DialogCode.Accepted
            DisplayMedia.compare(dm)
        dm.parent._set_manual_view.assert_called_once_with(selected_ids=[10, 12])
        dm.parent._set_compare_view.assert_not_called()


class TestSexDelegate:
    def test_sex_combo_offers_unknown(self):
        """The Sex column offers Unknown like the edit popups, not 'None'"""
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        with patch("matchypatchy.gui.display_media.ComboBoxDelegate") as delegate:
            DisplayMedia._set_delegates(dm)
        assert ['Unknown', 'Male', 'Female'] in [c.args[0] for c in delegate.call_args_list]


class TestIndividualPrefilter:
    """View from Manage Individuals filters rois, so the view must show rois"""

    def _refresh(self, prefilter):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.data_type = 0  # left on Full Images
        DisplayMedia.refresh_filters(dm, prefilter=prefilter)
        return dm

    @pytest.mark.parametrize("prefilter", [{"individual_id": 5}, {"individual_id": 0},
                                           {"unidentified_only": True}, {"media_ids": [1]}])
    def test_switches_to_rois(self, prefilter):
        dm = self._refresh(prefilter)
        assert dm.data_type == 1
        dm.show_type.setCurrentIndex.assert_called_once_with(1)
        # signals blocked so change_type does not load the table a second time
        dm.show_type.blockSignals.assert_any_call(True)
        dm.filterbar.individual_visible.assert_called_with(True)

    @pytest.mark.parametrize("prefilter", [None, {"no_roi_mids": [1, 2]}])
    def test_other_filters_keep_view_type(self, prefilter):
        dm = self._refresh(prefilter)
        assert dm.data_type == 0
        dm.show_type.setCurrentIndex.assert_not_called()


class TestMediaRois:
    """Clicking a media's # of Rois shows only that media's rois"""

    def _click(self, column, roi_count=2, data_type=0, edits_ok=True):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.data_type = data_type
        dm.media_table._columns = ["select", "thumbnail_path", "roi_count"]
        dm.media_table._data_filtered = pd.DataFrame({"id": [7], "roi_count": [roi_count]})
        dm.refresh_filters = MagicMock()
        dm.load_table = MagicMock()
        dm._drop_edits_to_change_view = MagicMock(return_value=edits_ok)
        DisplayMedia.show_media_rois(dm, SimpleNamespace(row=lambda: 0, column=lambda: column))
        return dm

    def test_count_click_filters_to_media_rois(self):
        dm = self._click(2)
        dm.refresh_filters.assert_called_once_with(prefilter={'media_ids': [7]})
        dm.load_table.assert_called_once()

    @pytest.mark.parametrize("kwargs", [{"column": 1}, {"column": 2, "roi_count": 0},
                                        {"column": 2, "data_type": 1},
                                        {"column": 2, "edits_ok": False}])
    def test_ignored(self, kwargs):
        dm = self._click(**kwargs)
        dm.refresh_filters.assert_not_called()
        dm.load_table.assert_not_called()

    def test_filter_keeps_only_clicked_media(self):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.mpDB.select.return_value = []
        dm._data_filtered = _sample_roi_data()
        dm.filters = dict(dm.filters, media_ids=[1])
        DisplayMedia.filter_data(dm)  # the helper mocks filter_data
        assert dm._data_filtered["id"].tolist() == [10, 11]


class TestNoRoiReload:
    """A reload after drawing rois looks the No ROI media up again, but only if that filter is on"""

    @pytest.mark.parametrize("applied, expected", [([1, 2], [2]), (False, False)])
    def test_reload_requeries_applied_no_roi(self, applied, expected):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.load_table = MagicMock()
        dm.filters = dict(dm.filters, no_roi_mids=applied)
        with patch("matchypatchy.gui.display_media.media_without_rois", return_value=[2]) as query:
            DisplayMedia.refresh_table(dm, reload=True)
        assert dm.filters['no_roi_mids'] == expected
        assert query.called == (applied is not False)
        dm.load_table.assert_called_once()


class TestBackToMedia:
    def test_back_shows_all_media(self):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.refresh_filters = MagicMock()
        dm.load_table = MagicMock()
        dm._drop_edits_to_change_view = MagicMock(return_value=True)
        DisplayMedia.back_to_media(dm)
        assert dm.data_type == 0
        dm.show_type.setCurrentIndex.assert_called_once_with(0)
        dm.refresh_filters.assert_called_once_with(prefilter=None)
        dm.load_table.assert_called_once()

    def test_back_keeps_missing_roi_filter(self):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = TestMediaRois()._click(2)
        dm.filters = dict(dm.filters, no_roi_mids=[7])  # was applied when clicked
        dm.refresh_filters.reset_mock()
        DisplayMedia.show_media_rois(dm, SimpleNamespace(row=lambda: 0, column=lambda: 2))
        assert dm._back_to_no_roi is True
        dm.refresh_filters.reset_mock()
        DisplayMedia.back_to_media(dm)
        dm.refresh_filters.assert_called_once_with(prefilter={'no_roi_mids': True})

    def test_back_kept_when_edits_not_dropped(self):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.load_table = MagicMock()
        dm._drop_edits_to_change_view = MagicMock(return_value=False)
        DisplayMedia.back_to_media(dm)
        assert dm.data_type == 1
        dm.load_table.assert_not_called()

    @pytest.mark.parametrize("data_type, media_ids, shown", [(1, [7], True), (1, False, False),
                                                             (0, [7], False)])
    def test_back_button_only_on_clicked_media_rois(self, data_type, media_ids, shown):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.data_type = data_type
        dm.filters = dict(dm.filters, media_ids=media_ids)
        DisplayMedia.toggle_filterbar_datatype(dm)
        dm.button_back.setVisible.assert_called_with(shown)


class TestSupersededLoad:
    """A slow load finishing after the view type changed must not be shown"""

    def _two_loads(self):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.mpDB.count.side_effect = lambda tbl: 5
        dm.handle_data_loaded = DisplayMedia.handle_data_loaded.__get__(dm)
        dm._apply_sort = MagicMock()
        dm._set_delegates = MagicMock()
        dm.close_alert = MagicMock()
        dm.show_alert = MagicMock()
        loaders = [MagicMock(), MagicMock()]
        with patch("matchypatchy.gui.display_media.FetchTableThread", side_effect=loaders), \
             patch("matchypatchy.gui.display_media.fetch_individual", return_value=pd.DataFrame()):
            dm.data_type = 1
            DisplayMedia.load_table(dm)
            dm.data_type = 0  # user switches to Full Images before the roi load finishes
            DisplayMedia.load_table(dm)
        return dm, loaders

    @staticmethod
    def _slot(signal):
        return signal.connect.call_args.args[0]

    def test_stale_results_are_ignored(self):
        dm, (old, new) = self._two_loads()
        self._slot(old.loaded_data)(pd.DataFrame({"id": [10]}))
        dm.media_table.receiveData.assert_not_called()
        self._slot(new.loaded_data)(pd.DataFrame({"id": [1]}))
        dm.media_table.receiveData.assert_called_once()

    def test_stale_done_keeps_progress_open(self):
        dm, (old, new) = self._two_loads()
        self._slot(old.done)()
        dm.close_alert.assert_not_called()
        self._slot(new.done)()
        dm.close_alert.assert_called_once()

    def test_previous_load_is_stopped_and_kept_until_finished(self):
        dm, (old, new) = self._two_loads()
        old.requestInterruption.assert_called_once()
        old.loaded_data.disconnect.assert_called_once()
        assert dm._loaders == [old, new]
        self._slot(old.finished)()
        assert dm._loaders == [new]


class TestSelectAllAfterReload:
    def test_reload_unchecks_select_all(self):
        """Reloaded rows are unticked, so the next Select All click selects again"""
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm._apply_sort = MagicMock()
        dm._set_delegates = MagicMock()
        DisplayMedia.handle_data_loaded(dm, pd.DataFrame({"id": [10], "select": [0]}))
        dm.button_select.setChecked.assert_called_with(False)


class TestDelete:
    @pytest.mark.parametrize("data_type, table", [(0, "media"), (1, "roi")])
    def test_deletes_the_selected_rows_at_once(self, data_type, table):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.data_type = data_type
        dm.load_table = MagicMock()
        dm.media_table._data_filtered = pd.DataFrame({"id": [10, 11, 12]})
        dm.media_table.selectedRows.return_value = [0, 2]
        with patch("matchypatchy.gui.display_media.AlertPopup") as alert:
            alert.return_value.exec.return_value = True
            DisplayMedia.delete(dm)
        dm.mpDB.delete.assert_called_once_with(table, "id IN (?, ?)", [10, 12])
        dm.mpDB.delete_emb.assert_not_called()
        dm.load_table.assert_called_once()


class TestEditThumbnail:
    """Double-clicking a thumbnail opens the edit popup for that row"""

    @pytest.fixture(autouse=True)
    def setup(self):
        self.dm = _make_display_media()
        self.dm.media_table._columns = ["select", "thumbnail_path", "filepath", "comment"]
        self.dm.edit_row = MagicMock()

    def _index(self, row, col):
        index = MagicMock()
        index.row.return_value = row
        index.column.return_value = col
        return index

    def test_thumbnail_opens_edit_popup(self):
        self.dm.edit_thumbnail(self._index(3, 1))
        self.dm.edit_row.assert_called_once_with(3)

    def test_other_columns_do_not_open_popup(self):
        for col in (0, 2, 3):
            self.dm.edit_thumbnail(self._index(3, col))
        self.dm.edit_row.assert_not_called()


class TestHeaders:
    def test_media_view_shows_extension(self):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.data_type = 0
        assert ["ext", "Extension"] in DisplayMedia._get_headers(dm).values()
        assert DisplayMedia._get_headers(dm)[3] == ["ext", "Extension"]  # after filepath
        dm.data_type = 1
        assert ["ext", "Extension"] not in DisplayMedia._get_headers(dm).values()

    def test_widths_follow_column_names(self):
        from matchypatchy.gui.display_media import DisplayMedia
        dm = _make_display_media()
        dm.media_table._columns = ["select", "filepath", "ext", "timestamp", "comment"]
        dm.view.horizontalHeader.return_value.defaultSectionSize.return_value = 100
        DisplayMedia._set_column_widths(dm)
        assert [c.args for c in dm.view.setColumnWidth.call_args_list] == [
            (0, 50), (1, 50), (2, 80), (3, 180), (4, 100)]
