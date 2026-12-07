"""
Popup for selecting and downloading ML models

"""

import logging
from PyQt6.QtWidgets import (QDialog, QVBoxLayout, QGridLayout, QProgressBar,
                             QComboBox, QCheckBox, QLabel, QDialogButtonBox)
from PyQt6.QtCore import Qt

from matchypatchy import models
from matchypatchy.threads.model_download_thread import DownloadMLThread


logger = logging.getLogger(__name__)


class MLDownloadPopup(QDialog):
    """
    Popup to select and download available ML models
    """
    def __init__(self, parent):
        super().__init__(parent)
        self.ml_dir = parent.cfg.ML_DIR
        # Update model yml
        update_confirmed = models.update_model_yml()
        logger.info(f"Model yaml update attempt: {update_confirmed}")
        # Load the model configuration after updating the YAML
        self.ml_cfg = models.load_model()
        self.models = self.ml_cfg['MODELS']
        self.checked_models = set()
        self.available_models = self.discover_models()
        # models queued or downloading
        self.pending = set()
        self._closing = False
        self.setWindowTitle("Select Models")

        # Create layout for the checkboxes and add it to the dialog
        layout = QVBoxLayout(self)
        self.models = list(self.models)  # convert to ordered list
        self.checkboxes = {}  # {model key: QCheckBox}
        # Group the checkboxes under a label per model type
        kinds = [("Detector Models", 'detector'), ("Re-Identification Models", 'reid'),
                 ("Viewpoint Models", 'viewpoint')]
        sections = [(title, [m for m in self.models if self.ml_cfg['MODELS'][m].get('kind') == kind])
                    for title, kind in kinds]
        listed = {m for _, keys in sections for m in keys}
        # anything in MODELS that isn't assigned a type
        sections.append(("Other Models", [m for m in self.models if m not in listed]))
        for title, keys in sections:
            keys = [m for m in keys if m in self.models]
            if not keys:
                continue
            if self.checkboxes:
                layout.addSpacing(10)
            label = QLabel(title)
            label.setStyleSheet("font-weight: bold;")
            layout.addWidget(label)
            for m in keys:
                checkbox = QCheckBox(m)
                checkbox.stateChanged.connect(self.toggle_checkbox)
                layout.addWidget(checkbox)
                self.checkboxes[m] = checkbox

        # Add OK and Cancel buttons
        layout.addSpacing(20)
        self.buttonBox = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        layout.addWidget(self.buttonBox, alignment=Qt.AlignmentFlag.AlignCenter)
        self.buttonBox.accepted.connect(self.accept)
        self.buttonBox.rejected.connect(self.reject)

        # Progress Bar (hidden at start)
        self.progress_bar = QProgressBar()
        self.progress_bar.setTextVisible(False)
        self.progress_bar.hide()
        layout.addWidget(self.progress_bar)

        # Warning Label (hidden at start)
        self.warning_label = QLabel()
        self.warning_label.hide()
        layout.addWidget(self.warning_label)

        # Create thread ONCE, keep it running
        self.build_thread = DownloadMLThread(self.ml_dir)
        self.build_thread.finished_ok.connect(self.on_download_result)
        self.build_thread.start()

        # check already downloaded models
        self.set_checkboxes()

    def discover_models(self):
        """Models whose files are all downloaded, {key: path}"""
        return models.downloaded_models(self.ml_dir, self.ml_cfg['MODELS'])

    def set_checkboxes(self):
        """Set checkboxes for already downloaded models"""
        for m in self.available_models.keys():
            self.checkboxes[m].setChecked(True)

    def toggle_checkbox(self):
        """Check which models are checked, see if any new ones are checked"""
        all_available = {m for m, checkbox in self.checkboxes.items() if checkbox.isChecked()}

        # See if any are newly checked (not downloaded or already queued)
        newly_checked = all_available - set(self.available_models.keys()) - self.pending
        if newly_checked:
            self.download_ml(newly_checked)

    def enable_close(self):
        """Enable the OK button to allow closing after download"""
        ok_button = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        ok_button.setEnabled(True)

    def disable_close(self):
        """Disable/Enable the OK button to prevent closing during download"""
        ok_button = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        ok_button.setEnabled(False)

    def download_ml(self, checked_models: set):
        """Queue models for download"""
        self.disable_close()
        self.progress_bar.setRange(0, 0)  # indefinite
        self.progress_bar.show()

        # Queue each model (thread-safe)
        for model_key in checked_models:
            self.pending.add(model_key)
            self.build_thread.queue_download(model_key)

    def on_download_result(self, key: str, ok: bool, message: str):
        """Handle one model's download result"""
        self.pending.discard(key)
        self.available_models = self.discover_models()
        if not ok:
            self.warning_label.setText(f"{key}: {message}")
            self.warning_label.show()
            # untick so it can be ticked again to retry
            checkbox = self.checkboxes[key]
            checkbox.blockSignals(True)
            checkbox.setChecked(False)
            checkbox.blockSignals(False)
        # done once nothing is left in the queue
        if not self.pending:
            self.progress_bar.hide()
            self.enable_close()

    def _stop_thread(self):
        """Stop the download thread (it otherwise keeps polling its queue)"""
        if getattr(self, "build_thread", None) is not None and self.build_thread.isRunning():
            self.build_thread.requestInterruption()
            return True
        return False

    def accept(self):
        """OK is only enabled when nothing is downloading; stop the idle thread and close"""
        if self._stop_thread():
            self.build_thread.wait()
        super().accept()

    def reject(self):
        """Cancel downloads, then close once the thread has stopped"""
        if self._closing:
            return
        if self._stop_thread():
            # closes when a running download has cleaned up its partial file
            self._closing = True
            self.buttonBox.setEnabled(False)
            self.build_thread.finished.connect(lambda: QDialog.reject(self))
            return
        super().reject()


class MLOptionsPopup(QDialog):
    """
    Popup to select ML model options from available models
    1) Sequence (checkbox)
    2) Detector (dropdown)
    3) Re-ID (dropdown)
    4) Viewpoint (dropdown)
    """
    def __init__(self, parent):
        super().__init__(parent)
        self.ml_dir = parent.cfg.ML_DIR
        self.ml_cfg = models.load_model()
        self.available_models = self.discover_models()

        self.setWindowTitle('Model Options')
        layout = QVBoxLayout()
        layout.addSpacing(10)

        # Sequence
        self.sequence = QCheckBox("Calculate Sequence")
        self.sequence.setStyleSheet("""QCheckBox {padding: 5px;}
                                       QCheckBox::indicator {width: 25px; height: 25px;}""")
        layout.addWidget(self.sequence)

        # Detector
        self.detector_label = QLabel("Select Detector Model:")
        self.detector = QComboBox()
        layout.addWidget(self.detector_label)
        layout.addWidget(self.detector)
        self.available_detectors = ['None'] + self.get_subset('detector')
        self.detector.addItems(self.available_detectors)

        # Re-ID
        self.reid_label = QLabel("Select Re-Identification Model:")
        self.reid = QComboBox()
        layout.addWidget(self.reid_label)
        layout.addWidget(self.reid)
        self.available_reids = self.get_subset('reid')
        self.reid.addItems(self.available_reids)

        # Viewpoint
        self.viewpoint_label = QLabel("Select Viewpoint Model:")
        self.viewpoint = QComboBox()
        layout.addWidget(self.viewpoint_label)
        layout.addWidget(self.viewpoint)
        self.available_viewpoints = ['None'] + self.get_subset('viewpoint')
        self.viewpoint.addItems(self.available_viewpoints)

        # Ok/Cancel
        layout.addSpacing(20)
        self.buttonBox = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        layout.addWidget(self.buttonBox, alignment=Qt.AlignmentFlag.AlignCenter)
        self.buttonBox.accepted.connect(self.accept)
        self.buttonBox.rejected.connect(self.reject)

        self.setLayout(layout)

    def discover_models(self):
        """Models whose files are all downloaded, {key: path to the main file}"""
        return models.downloaded_models(self.ml_dir, self.ml_cfg['MODELS'])

    def get_subset(self, subset):
        """Downloaded models of the given kind (eg. 'reid'), in models.yml order"""
        return [m for m, spec in self.ml_cfg['MODELS'].items()
                if spec.get('kind') == subset and m in self.available_models]

    def select_sequence(self):
        """Return whether sequence is checked"""
        return self.sequence.isChecked()

    def select_detector(self):
        """Return the selected detector model"""
        if self.detector.currentIndex() == 0:
            return None
        else:
            selected_DETECTOR_KEY = self.available_detectors[self.detector.currentIndex()]
            return selected_DETECTOR_KEY

    def select_reid(self):
        """Return the selected re-identification model"""
        if len(self.available_reids) == 0:
            return None
        else:
            selected_REID_KEY = self.available_reids[self.reid.currentIndex()]
            return selected_REID_KEY

    def select_viewpoint(self):
        """Return the selected viewpoint model"""
        if self.viewpoint.currentIndex() == 0:
            return None
        else:
            selected_VIEWPOINT_KEY = self.available_viewpoints[self.viewpoint.currentIndex()]
            return selected_VIEWPOINT_KEY

    def return_selections(self):
        """Return the current selections for sequence, detector, re-identification, and viewpoint."""
        sequence_checked = self.select_sequence()
        DETECTOR_KEY = self.select_detector()
        REID_KEY = self.select_reid()
        VIEWPOINT_KEY = self.select_viewpoint()
        return {"sequence_checked": sequence_checked,
                "DETECTOR_KEY": DETECTOR_KEY,
                "REID_KEY": REID_KEY,
                "VIEWPOINT_KEY": VIEWPOINT_KEY}
