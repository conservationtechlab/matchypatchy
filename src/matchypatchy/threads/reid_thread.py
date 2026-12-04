"""
Thread Class for Processing Viewpoint and Miew Embedding

"""
import logging

import animl
from numpy import argmax
import pandas as pd

from PyQt6.QtCore import QThread, pyqtSignal

from matchypatchy.models import get_path, get_model_params
from matchypatchy.database.media import fetch_roi, filepath_sql

# from matchypatchy.pairx.core import explain
# from matchypatchy.pairx import xai_dataset

logger = logging.getLogger(__name__)


class ReIDThread(QThread):
    prompt_update = pyqtSignal(str)  # Signal to update the alert prompt
    progress_update = pyqtSignal(int)  # Signal to update the progress bar
    done = pyqtSignal()

    def __init__(self, mpDB, cfg, mloptions):
        super().__init__()
        self.mpDB = mpDB
        self.cfg = cfg
        self.device = self.cfg.DEVICE
        self.batch_size = cfg.REID_BATCH_SIZE  # rois per viewpoint / re-id model run
        self.decode_processes = cfg.DECODE_PROCESSES  # animl decodes batches in this many processes
        self.reid_key = mloptions['REID_KEY']
        self.viewpoint_key = mloptions['VIEWPOINT_KEY']
        self.reid_filepath = get_path(self.cfg.ML_DIR, self.reid_key)
        self.reid_params = get_model_params(self.reid_key)
        self.viewpoint_filepath = get_path(self.cfg.ML_DIR, self.viewpoint_key)
        self.viewpoint_params = get_model_params(self.viewpoint_key)
        self.failed = set()  # files that couldn't be read

    def run(self):
        """Process viewpoint and embeddings for ROIs"""
        # ROIS must be fetched after start() to chain with animl
        self.rois = fetch_roi(self.mpDB)

        if self.rois.empty:
            self.prompt_update.emit("No ROIs found, please run detection first...")
            self.done.emit()
            return

        # need only media that has corresponding ROIs
        media = self.mpDB.query(f"""
            SELECT roi.id, roi.media_id,
                {filepath_sql('uploads.base_dir', 'media.relative_path')} AS filepath,
                media.external_id, media.camera_id, media.sequence_id
            FROM roi
            JOIN media ON roi.media_id = media.id
            LEFT JOIN uploads ON media.base_dir_id = uploads.id
        """)
        self.media = pd.DataFrame(media, columns=["roi_id", "media_id", "filepath",
                                                  "external_id", "camera_id", "sequence_id"])

        self.image_paths = pd.Series(self.media["filepath"].values, index=self.media["roi_id"]).to_dict()
        self.rois['filepath'] = self.rois['roi_id'].map(self.image_paths)

        if not self.isInterruptionRequested():
            self.prompt_update.emit("Calculating viewpoint...")
            self.get_viewpoint()
        if not self.isInterruptionRequested():
            self.prompt_update.emit("Calculating embeddings...")
            self.get_embeddings()
        if not self.isInterruptionRequested():
            self.prompt_update.emit("Processing complete!")
            self.done.emit()

    def get_viewpoint(self):
        """Process viewpoint for ROIs"""
        # if no viewpoint model selected, skip
        if self.viewpoint_filepath is None:
            return

        # filter rois without viewpoint
        filtered_rois = self.rois[self.rois['viewpoint'].isna()]
        n_rois = len(filtered_rois)
        if n_rois > 0:
            # no box to crop yet; these still count toward the progress bar
            boxed = filtered_rois[filtered_rois['bbox_x'] != -1].reset_index(drop=True)
            skipped = n_rois - len(boxed)
            if len(boxed) > 0:
                model, classes = animl.load_classifier(self.viewpoint_filepath, device=self.device)
                batches = animl.iter_manifest_batches(boxed,
                                                      resize_width=self.viewpoint_params[0],
                                                      resize_height=self.viewpoint_params[0],
                                                      normalize=self.viewpoint_params[1],
                                                      crop=True,
                                                      letterbox=False,
                                                      batch_size=self.batch_size,
                                                      decode_processes=self.decode_processes)
                try:
                    # Cancel is checked before each batch, animl then raises Cancelled
                    for step in animl.classify_batches(model, batches, should_cancel=self.isInterruptionRequested):
                        for filepath in boxed.iloc[step.failed]['filepath']:
                            self._file_failed(filepath)
                        # step.rows: the boxed row of each prediction, unreadable files left out
                        # TODO process by sequence
                        # the whole batch in one commit
                        if step.predictions is not None:
                            self.mpDB.batch_edit("roi", {boxed.at[row, 'roi_id']: {"viewpoint": int(value)}
                                                         for row, value in zip(step.rows, argmax(step.predictions, axis=1))})
                        self.progress_update.emit(round(100 * (skipped + step.progress.items_done) / n_rois))
                except animl.Cancelled:
                    return
            # the last batch already reported 100
            else:
                self.progress_update.emit(100)

    def get_embeddings(self):
        """Process embeddings for ROIs"""
        # If no reid model selected, skip
        if self.reid_filepath is None:
            self.prompt_update.emit("No Re-ID model selected, skipping embedding extraction...")
            return

        # rois without an embedding from the active model (mpDB.set_emb_model), see emb_sql
        filtered_rois = self.rois[self.rois['emb'] == 0]
        n_rois = len(filtered_rois)
        if n_rois > 0:
            # no box to crop yet; these still count toward the progress bar
            boxed = filtered_rois[filtered_rois['bbox_x'] != -1].reset_index(drop=True)
            skipped = n_rois - len(boxed)
            if len(boxed) > 0:
                model = animl.load_reid(self.reid_filepath, device=self.device)
                # as extract_reid_embeddings loads them
                batches = animl.iter_manifest_batches(boxed,
                                                      resize_width=self.reid_params[0],
                                                      resize_height=self.reid_params[0],
                                                      normalize=self.reid_params[1],
                                                      crop=True,
                                                      letterbox=False,
                                                      batch_size=self.batch_size,
                                                      decode_processes=self.decode_processes)
                try:
                    # Cancel is checked before each batch, animl then raises Cancelled
                    for step in animl.embed_batches(model, batches, should_cancel=self.isInterruptionRequested):
                        for filepath in boxed.iloc[step.failed]['filepath']:
                            self._file_failed(filepath)
                        # step.rows: the boxed row of each embedding, unreadable files left out
                        # the whole batch in one add and commit; also records the rois in roi_embedding under this model
                        if step.embeddings is not None:
                            self.mpDB.add_emb([boxed.at[row, 'roi_id'] for row in step.rows], step.embeddings,
                                              model=self.reid_key)
                        self.progress_update.emit(round(100 * (skipped + step.progress.items_done) / n_rois))
                except animl.Cancelled:
                    return
            # the last batch already reported 100
            else:
                self.progress_update.emit(100)

    def _file_failed(self, filepath):
        """Log a file that couldn't be read and carry on with the rest"""
        if filepath not in self.failed:
            logger.warning("Could not read %s, skipping it", filepath)
            self.failed.add(filepath)


"""
# NOTE: Currently disabled until torch is returned as a dependency
class PairXThread(QThread):
    explained_img = pyqtSignal(list)  # Signal to update the alert prompt
    done = pyqtSignal()

    def __init__(self, query, match, model):
        super().__init__()
        self.query = query
        self.match = match
        self.model = model
        self.device = config.load_cfg('DEVICE')
        self.img_transforms = transforms.Compose([transforms.Resize((440, 440)),
                                                  transforms.ToTensor(),
                                                  transforms.Normalize(mean=[0.485, 0.456, 0.406],
                                                                       std=[0.229, 0.224, 0.225])])

    def run(self):
        explained_imgs = self.explain()
        self.explained_img.emit(explained_imgs[0])
        self.done.emit()

    def explain(self):
        img_0, img_1, img_np_0, img_np_1 = xai_dataset.get_img_pair_from_paths(self.device, self.query, self.match,
                                                                               (440,440), self.img_transforms)
        explained_imgs = explain(self.device, img_0, img_1,
                                 img_np_0, img_np_1,
                                 self.model, ["backbone.blocks.3"],
                                 k_lines=20, k_colors=10)
        return explained_imgs

    def get_bbox(self, roi):
        '''
        Return the bbox coordinates for a given roi row
        '''
        return roi[['bbox_x', 'bbox_y', 'bbox_w', 'bbox_h']]
"""
