"""
Functions for Handling Config Yaml

"""
import os
import sys
from pathlib import Path
import yaml
import animl
import logging

logger = logging.getLogger(__name__)

# animl decode processes: half the cores up to 8; fewer than 4 decoded no faster than serial (0)
DEFAULT_DECODE_PROCESSES = min(8, (os.cpu_count() or 1) // 2)
DEFAULT_DECODE_PROCESSES = DEFAULT_DECODE_PROCESSES if DEFAULT_DECODE_PROCESSES >= 4 else 0


class mpConfig():
    def __init__(self, home_dir):
        """Initiate configuration file with default values if not present"""

        home_dir = Path(home_dir)

        # initiate defualts
        self.HOME_DIR = home_dir
        self.CONFIG_PATH = home_dir / '.config.yml'
        self.DB_DIR = home_dir / 'Database'
        self.ML_DIR = home_dir / 'Models'
        self.THUMBNAIL_DIR = home_dir / 'Thumbnails'
        self.FRAME_DIR = home_dir / 'Frames'
        self.DETECTOR_BATCH_SIZE = 1
        # not in the settings dialog yet: the re-id models can't run batches > 1
        self.REID_BATCH_SIZE = 1
        self.DECODE_PROCESSES = DEFAULT_DECODE_PROCESSES
        self.N_FRAMES = 3
        self.SMART_FRAMES = True
        self.VIDEO_FPS = 1
        self.REID_KEY = None
        self.VIEWPOINT_KEY = None
        self.DETECTOR_KEY = None
        self.KNN = 100
        self.SEQUENCE_DURATION = 60
        # Check if CUDA is available and set DEVICE accordingly
        providers = animl.get_onnx_device(quiet=True)
        if "CUDAExecutionProvider" in providers:
            self.DEVICE = "CUDAExecutionProvider"
        else:
            self.DEVICE = "CPUExecutionProvider"

        # load configuration if it exists
        if home_dir.exists():
            self.load()
        # create a new project folder and save
        else:
            home_dir.mkdir(parents=True, exist_ok=True)
            # create necessary project folders
            self.create_folders()
            # save to yaml
            self.save()

    def load(self):
        """Load configuration from the YAML file if it exists."""
        if self.CONFIG_PATH.exists():
            with open(self.CONFIG_PATH, 'r') as cfg_file:
                cfg = yaml.safe_load(cfg_file)
                # project folders always live inside the opened folder; the saved
                # absolute paths go stale when a project is moved or copied
                self.DB_DIR = self.HOME_DIR / 'Database'
                self.ML_DIR = self.HOME_DIR / 'Models'
                self.THUMBNAIL_DIR = self.HOME_DIR / 'Thumbnails'
                self.FRAME_DIR = self.HOME_DIR / 'Frames'
                self.DETECTOR_BATCH_SIZE = cfg.get('DETECTOR_BATCH_SIZE', 1)
                self.REID_BATCH_SIZE = cfg.get('REID_BATCH_SIZE', 1)
                self.DECODE_PROCESSES = cfg.get('DECODE_PROCESSES', DEFAULT_DECODE_PROCESSES)
                self.VIDEO_FPS = cfg.get('VIDEO_FPS', 1)
                self.N_FRAMES = cfg.get('N_FRAMES', 3)
                self.SMART_FRAMES = cfg.get('SMART_FRAMES', True)

                self.REID_KEY = cfg.get('REID_KEY', None)
                self.VIEWPOINT_KEY = cfg.get('VIEWPOINT_KEY', None)
                self.DETECTOR_KEY = cfg.get('DETECTOR_KEY', None)
                self.KNN = cfg.get('KNN', 100)
                self.SEQUENCE_DURATION = cfg.get('SEQUENCE_DURATION', 60)
                self.DEVICE = cfg.get('DEVICE', "CPUExecutionProvider")

        # config file not found, save the current defaults
        else:
            logger.info(f"Configuration file not found at {self.CONFIG_PATH}. Saving default configuration.")
            self.HOME_DIR.mkdir(parents=True, exist_ok=True)
            self.set_default()
            self.save()

        # make sure all necessary directories exist
        self.create_folders()

    def save(self):
        """Save the current configuration to the YAML file."""
        output_cfg = {
            'HOME_DIR': str(self.HOME_DIR),
            'DB_DIR': str(self.DB_DIR),
            'ML_DIR': str(self.ML_DIR),
            'THUMBNAIL_DIR': str(self.THUMBNAIL_DIR),
            'DETECTOR_BATCH_SIZE': self.DETECTOR_BATCH_SIZE,
            'REID_BATCH_SIZE': self.REID_BATCH_SIZE,
            'DECODE_PROCESSES': self.DECODE_PROCESSES,
            'VIDEO_FPS': self.VIDEO_FPS,
            'N_FRAMES': self.N_FRAMES,
            'SMART_FRAMES': self.SMART_FRAMES,
            'REID_KEY': self.REID_KEY,
            'VIEWPOINT_KEY': self.VIEWPOINT_KEY,
            'DETECTOR_KEY': self.DETECTOR_KEY,
            'KNN': self.KNN,
            'SEQUENCE_DURATION': self.SEQUENCE_DURATION,
            'DEVICE': self.DEVICE,
        }
        with open(self.CONFIG_PATH, 'w') as cfg_file:
            yaml.dump(output_cfg, cfg_file)

    def set_default(self):
        """Reset the configuration to default values."""
        self.DB_DIR = self.HOME_DIR / 'Database'
        self.ML_DIR = self.HOME_DIR / 'Models'
        self.THUMBNAIL_DIR = self.HOME_DIR / 'Thumbnails'
        self.FRAME_DIR = self.HOME_DIR / 'Frames'
        self.DETECTOR_BATCH_SIZE = 1
        # not in the settings dialog yet: the re-id models can't run batches > 1
        self.REID_BATCH_SIZE = 1
        self.DECODE_PROCESSES = DEFAULT_DECODE_PROCESSES
        self.VIDEO_FPS = 1
        self.N_FRAMES = 3
        self.SMART_FRAMES = True
        self.REID_KEY = None
        self.VIEWPOINT_KEY = None
        self.DETECTOR_KEY = None
        self.KNN = 100
        self.SEQUENCE_DURATION = 60
        if "CUDAExecutionProvider" in animl.get_onnx_device(quiet=True):
            self.DEVICE = "CUDAExecutionProvider"
        else:
            self.DEVICE = "CPUExecutionProvider"

    def create_folders(self):
        """Create necessary project folders if they do not exist."""
        self.DB_DIR.mkdir(parents=True, exist_ok=True)
        self.ML_DIR.mkdir(parents=True, exist_ok=True)
        self.THUMBNAIL_DIR.mkdir(parents=True, exist_ok=True)
        self.FRAME_DIR.mkdir(parents=True, exist_ok=True)

    def update(self, key_dict):
        """Update the configuration with new key-value pairs."""
        for key, value in key_dict.items():
            setattr(self, key, value)

        # rewrite config
        self.save()

    def update_home_dir(self, home_dir):
        """Update the home directory and related paths."""
        self.HOME_DIR = Path(home_dir)
        self.DB_DIR = self.HOME_DIR / 'Database'
        self.ML_DIR = self.HOME_DIR / 'Models'
        self.THUMBNAIL_DIR = self.HOME_DIR / 'Thumbnails'
        self.FRAME_DIR = self.HOME_DIR / 'Frames'
        self.save()


# ==============================================================================
def resource_path(relative_path):
    # TODO: test with installer
    """ Get path to resource whether running in dev or installed bundle """
    if getattr(sys, 'frozen', False):
        return os.path.join(sys._MEIPASS, relative_path)

    if "__file__" in globals() or "__file__" in locals():
        current_location = Path(__file__).resolve()
        if 'site-packages' in current_location.parts:
            matchypatchy_dir = current_location.parents[0]  # Go up 1 level
        else:
            matchypatchy_dir = current_location.parents[2]  # Go up 2 levels
        # Assumes this function is in src/matchypatchy/
        return matchypatchy_dir / relative_path

    return os.path.abspath(relative_path)


def asset_path(relative_path):
    """ Get path to resource whether running in dev or installed bundle """
    if getattr(sys, 'frozen', False):
        return os.path.join(sys._MEIPASS, relative_path)

    if "__file__" in globals() or "__file__" in locals():
        current_location = Path(__file__).resolve()

        if 'site-packages' in current_location.parts:
            matchypatchy_dir = current_location.parents[0]  # tbd
        else:
            matchypatchy_dir = current_location.parents[0]
        # Assumes this function is in src/matchypatchy/
        return matchypatchy_dir / 'assets' / relative_path

    return os.path.abspath(relative_path)
