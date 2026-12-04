"""
QThread Class for Processing BBox, Frames, BuildFileManifest with ANIML

"""
import logging
from pathlib import Path
import animl
import pandas as pd

from PyQt6.QtCore import QThread, pyqtSignal

from matchypatchy.database.thumbnails import save_roi_thumbnail
from matchypatchy.database.media import get_sha256, native_relative_path
from matchypatchy.models import get_path, get_model_params, load_model


logger = logging.getLogger(__name__)


class BuildManifestThread(QThread):
    """
    Thread for launching buildfilemanifest
    """
    manifest = pyqtSignal(pd.DataFrame)

    def __init__(self, directory, timezone):
        super().__init__()
        self.directory = directory
        self.timezone = timezone

    def run(self):
        """Build the manifest; Cancel stops it between files and nothing is emitted"""
        try:
            self.data = animl.build_file_manifest(self.directory, exif=True, data_timezone=self.timezone,
                                                  should_cancel=self.isInterruptionRequested)
        except animl.Cancelled:
            return
        self.manifest.emit(self.data)


class VerifyNewBaseDirsThread(QThread):
    """
    Thread for launching buildfilemanifest
    """
    not_in_db = pyqtSignal(list)
    not_in_new_directory = pyqtSignal(list)
    finished = pyqtSignal()

    def __init__(self, parent, updates):
        super().__init__()
        self.mpDB = parent.mpDB
        self.base_dirs = parent.base_dirs
        self.updates = updates
        self.not_found_in_db = []
        self.not_found_in_new_directory = []

    def run(self):
        for update in self.updates:
            if not self.isInterruptionRequested():
                base_dir_id = update[0]
                directory = update[1]
                media = self.mpDB.select("media", columns="relative_path, sha256", row_cond="base_dir_id=?", params=(base_dir_id,))
                # Saving only swaps base_dir, so each file must sit at its relative path under the new directory
                expected = set()
                hash_not_found_in_new_directory = []
                for relative_path, sha256 in media:
                    filepath = Path(directory, native_relative_path(relative_path))
                    expected.add(filepath)
                    if get_sha256(filepath) != sha256:
                        hash_not_found_in_new_directory.append(relative_path)
                self.not_found_in_new_directory.append(hash_not_found_in_new_directory)

                # Files in the new directory that no media of this upload would point to
                try:
                    new_data = animl.build_file_manifest(directory, exif=False,
                                                         should_cancel=self.isInterruptionRequested)
                except animl.Cancelled:
                    return
                hash_not_found_in_db = [f for f in new_data.get('filepath', []) if Path(f) not in expected]
                self.not_found_in_db.append(hash_not_found_in_db)

        # Emit signals if the thread was not interrupted
        if not self.isInterruptionRequested():
            self.not_in_db.emit(self.not_found_in_db)
            self.not_in_new_directory.emit(self.not_found_in_new_directory)
            self.finished.emit()


class AnimlThread(QThread):
    prompt_update = pyqtSignal(str)  # Signal to update the alert prompt
    progress_update = pyqtSignal(int)  # Signal to update the progress bar

    def __init__(self, mpDB, cfg, DETECTOR_KEY):
        super().__init__()
        self.mpDB = mpDB
        self.ml_dir = Path(cfg.ML_DIR)
        self.smart_frames = cfg.SMART_FRAMES
        self.fps = cfg.VIDEO_FPS
        self.n_frames = cfg.N_FRAMES
        self.thumbnail_dir = cfg.THUMBNAIL_DIR
        self.device = cfg.DEVICE
        self.batch_size = cfg.DETECTOR_BATCH_SIZE  # images or video frames per detector run
        self.decode_processes = cfg.DECODE_PROCESSES  # animl decodes batches in this many processes
        self.confidence_threshold = 0.1
        self.DETECTOR_KEY = DETECTOR_KEY
        self.md_filepath = get_path(self.ml_dir, DETECTOR_KEY)
        self.resize = get_model_params(DETECTOR_KEY)[0]

        self.media = None  # loaded in run(), off the GUI thread
        self.rois = None
        self.images = None
        self.video = None
        self.to_process = 0
        self.progress_count = 0
        self.failed = set()  # files that couldn't be read
        self.detector = None  # loaded in run(), off the GUI thread

    def run(self):
        self.prompt_update.emit("Loading media...")
        self._load_media()
        if self.DETECTOR_KEY is not None:
            model_type = load_model('MODELS')[self.DETECTOR_KEY]['model_type']
            self.prompt_update.emit("Loading detector...")
            self.detector = animl.load_detector(self.md_filepath, model_type=model_type, 
                                                device=self.device, quiet=False)
        # imported ROIs without a box stay as they are when there's no detector to find one
        if self.detector is None:
            self.rois = self.rois.iloc[0:0]
        # pull out images and videos from media
        self.prompt_update.emit("Extracting frames...")
        self.images = animl.get_images(self.media)
        self.videos = animl.get_videos(self.media)
        # total to process for progress bar
        self.to_process = len(self.images) + len(self.rois) + len(self.videos)
        # extract frames from videos at specified fps
        if self.smart_frames:
            self.videos = animl.extract_frames(self.videos, fps=self.fps)
        # smart frames is off, extract n_frames from each video
        else:
            # extract at least 1 frame
            if self.n_frames < 1:
                self.n_frames = 1
            self.videos = animl.extract_frames(self.videos, frames=self.n_frames)

        if self.to_process > 0:
            self.prompt_update.emit("Detecting animals...")
            self.detect_images()
            self.prompt_update.emit("Selecting best video frames...")
            self.detect_videos()

    def detect_images(self):
        """Extract bboxes for images using ANIML"""

        # detect new images; without a detector, take them one at a time
        if self.detector is None:
            batches = ((self.images.iloc[[i]], None) for i in range(len(self.images)))
        else:
            batches = self._detect_batches(self.images)
        for image_batch, detections in batches:
            if self.isInterruptionRequested():
                break

            # if no detector is selected, use the full image as the ROI
            if self.detector is None:
                detections = pd.DataFrame([{
                    'id': img['id'],
                    'frame': 0,
                    'bbox_x': 0,
                    'bbox_y': 0,
                    'bbox_w': 1,
                    'bbox_h': 1,
                    'filepath': img['filepath'],
                    'ext': img['ext']
                } for _, img in image_batch.iterrows()])

            # detector results
            else:
                if detections is None:
                    self.progress_count += len(image_batch)
                    self.progress_update.emit(round(100 * (self.progress_count / self.to_process)))
                    continue
                detections = animl.parse_detections(detections, manifest=image_batch)
                detections = animl.get_animals(detections)

            for _, roi in detections.iterrows():
                frame = roi['frame'] if 'frame' in roi.index else 0

                bbox_x = roi['bbox_x']
                bbox_y = roi['bbox_y']
                bbox_w = roi['bbox_w']
                bbox_h = roi['bbox_h']

                # embedded later by Process
                roi_id = self.mpDB.add_roi(roi['id'],  #media id
                                           frame,
                                           bbox_x, bbox_y, bbox_w, bbox_h,
                                           viewpoint=None,
                                           individual_id=None,
                                           commit=False)
                # save thumbnails
                roi_thumbnail = save_roi_thumbnail(self.thumbnail_dir,
                                                   roi['filepath'],
                                                   roi['ext'],
                                                   frame,
                                                   bbox_x, bbox_y, bbox_w, bbox_h)
                self.mpDB.add_thumbnail("roi", roi_id, roi_thumbnail, commit=False)

            # increment progress and emit signal; the whole batch in one commit
            self._mark_done(image_batch, 'id')
            self.progress_count += len(image_batch)
            self.progress_update.emit(round(100 * (self.progress_count / self.to_process)))

        # Process existing rois without bbox; several can share a file, which is detected once
        for files, detections in self._detect_batches(self.rois.drop_duplicates('filepath')):
            if self.isInterruptionRequested():
                break
            roi_batch = self.rois[self.rois['filepath'].isin(files['filepath'])]

            if detections is None:
                self.progress_count += len(roi_batch)
                self.progress_update.emit(round(100 * (self.progress_count / self.to_process)))
                continue
            detections = animl.parse_detections(detections, manifest=roi_batch)
            detections = animl.get_animals(detections)
            # each ROI takes its most confident detection (writing them all left the last one)
            detections = detections.sort_values('conf', ascending=False).drop_duplicates('id')

            # embedded later by Process; the whole batch in one commit
            self.mpDB.batch_edit('roi', {roi['id']: {"bbox_x": roi['bbox_x'], "bbox_y": roi['bbox_y'],
                                                     "bbox_w": roi['bbox_w'], "bbox_h": roi['bbox_h']}
                                         for _, roi in detections.iterrows()})

            self._mark_done(roi_batch, 'media_id')
            self.progress_count += len(roi_batch)
            self.progress_update.emit(round(100 * (self.progress_count / self.to_process)))

    def detect_videos(self):
        """Get bounding boxes for media and rois without bbox using ANIML detector"""

        # 2 GET BOXES; with a detector, each video as soon as its last frame is done
        if self.detector is None:
            videos = ((media_id, video, None) for media_id, video in self.videos.groupby('id'))
        else:
            # create a generator for videos
            videos = self._finished_videos()
        for media_id, video, results in videos:
            if not self.isInterruptionRequested():

                # if no detector is selected, use the whole first frame as the ROI, as for images
                if self.detector is None:
                    top_frames = video.iloc[[0]].assign(bbox_x=0, bbox_y=0, bbox_w=1, bbox_h=1)
                else:
                    if results is None:
                        self.progress_count += 1
                        self.progress_update.emit(round(100 * (self.progress_count / self.to_process)))
                        continue
                    results = animl.parse_detections(results, manifest=video, score=True)
                    detections = animl.get_animals(results)

                    # get best frames based on score, if there are fewer than n_frames, take all
                    top_frames = detections.nlargest(self.n_frames, 'score')

                for _, roi in top_frames.iterrows():
                    frame = roi['frame'] if 'frame' in roi.index else 0
                    bbox_x = roi['bbox_x']
                    bbox_y = roi['bbox_y']
                    bbox_w = roi['bbox_w']
                    bbox_h = roi['bbox_h']

                    # embedded later by Process
                    roi_id = self.mpDB.add_roi(media_id, int(frame),
                                               bbox_x, bbox_y, bbox_w, bbox_h,
                                               viewpoint=None,
                                               individual_id=None,
                                               commit=False)
                    # save thumbnails
                    roi_thumbnail = save_roi_thumbnail(self.thumbnail_dir,
                                                       roi['filepath'], roi['ext'], frame,
                                                       bbox_x, bbox_y, bbox_w, bbox_h)
                    self.mpDB.add_thumbnail("roi", roi_id, roi_thumbnail, commit=False)
                self._mark_done(video.iloc[[0]], 'id')
            self.progress_count += 1
            self.progress_update.emit(round(100 * (self.progress_count / self.to_process)))

    def _load_media(self):
        """
        Select the media and ROIs still waiting on detection

        Called at the start of run() rather than in __init__: the thread is built on the
        GUI thread, where these queries froze the progress popup on large databases,
        and by run() sequencing has finished so the rows are current.
        """
        # select media that haven't been through detection and have no rois
        media, column_names = self.mpDB.get_media_with_filepath(
            row_cond="m.detection_done = 0 AND NOT EXISTS (SELECT 1 FROM roi WHERE roi.media_id = m.id)")
        self.media = pd.DataFrame(media or [], columns=column_names)

        # select rois imported without a bbox whose media hasn't been through detection
        rois, column_names = self.mpDB.all_media(row_cond="roi.bbox_x = -1 AND media.detection_done = 0")
        self.rois = pd.DataFrame(rois or [], columns=column_names)
        self.rois = self.rois.drop(columns=['bbox_x', 'bbox_y', 'bbox_w', 'bbox_h'])

    def _mark_done(self, manifest, media_column):
        """
        Mark the manifest's media as through detection, except files that couldn't be read

        Called once per batch (per video for videos) after its rois and thumbnails are
        added with commit=False: this commit saves them all, one commit per batch
        instead of two per roi. Commits even with nothing to mark, so no write is left pending.
        """
        read = manifest[~manifest['filepath'].isin(self.failed)]
        self.mpDB.mark_detection_done(read[media_column].unique(), commit=False)
        # commit batch to db
        self.mpDB.db.commit()

    def _detect_batches(self, manifest, **kwargs):
        """
        Run the detector over the manifest one batch at a time, yielding each batch's
        manifest rows and their results (None if none of the batch's files could be read)

        Used by detect_images, for rois without a box, and by _finished_videos. It replaces
        calling animl.detect once per batch, which built a new loader every time: one loader
        for the whole manifest keeps loading the next batch while the detector runs.
        Cancel is checked before each batch; animl then raises Cancelled, which ends it.
        Files that couldn't be read are logged and added to self.failed.
        """
        # nothing to detect, eg. no rois without a box; don't build a loader
        if manifest.empty:
            return
        manifest = manifest.reset_index(drop=True)
        batches = animl.iter_manifest_batches(manifest, self.resize, self.resize, batch_size=self.batch_size,
                                              decode_processes=self.decode_processes)
        try:
            for step in animl.detect_batches(self.detector, batches,
                                             confidence_threshold=self.confidence_threshold,
                                             should_cancel=self.isInterruptionRequested, **kwargs):
                failed = set(manifest.iloc[step.failed]['filepath'])
                for filepath in failed - self.failed:
                    logger.warning("Could not read %s, skipping it", filepath)
                self.failed |= failed
                # animl batches consecutive manifest rows
                rows = manifest.iloc[step.index * self.batch_size:(step.index + 1) * self.batch_size]
                yield rows, step.results or None
        except animl.Cancelled:
            return

    def _finished_videos(self):
        """
        Detect all video frames, yielding (media id, frames, results) for each video once
        its last frame is done; results is None if none of its frames could be read

        Used by detect_videos. Frames of different videos share batches, so a batch can
        end partway through a video: its results are kept until the rest of it is done.
        """
        # frames left to detect and detections held so far, per video
        remaining = self.videos['filepath'].value_counts().to_dict()
        found = {}
        # calculate clarity for each frame, so the best frames can be selected later
        for frames, results in self._detect_batches(self.videos, calculate_clarity=True):
            # hold this batch's detections until their video is complete
            for result in results or []:
                found.setdefault(result['filepath'], []).append(result)
            # count off this batch's frames; yield each video whose last frame is done
            for filepath, n in frames['filepath'].value_counts().items():
                remaining[filepath] -= n
                if remaining[filepath] == 0:
                    video = self.videos[self.videos['filepath'] == filepath]
                    yield video['id'].iloc[0], video, found.pop(filepath, None)
