"""
Functions for managing ML models

"""
import os
import sys
import tempfile
import httpx
import yaml
import logging
from pathlib import Path

from matchypatchy import __version__
from matchypatchy.config import asset_path


logger = logging.getLogger(__name__)

MODELS_YML_URL = "https://sandiegozoo.app.box.com/shared/static/8o59iqmvjfic9btuarijfk30oocr5xkf.yml"

# the models.yml layout this release reads; a file with another SCHEMA is never used
SCHEMA = 1

DEV = False

def user_data_dir():
    """Return the user data directory for storing models.yml."""
    # macOS
    if DEV:
        return asset_path("models.yml").parent

    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/MatchyPatchy"
    # Windows
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home())) / "MatchyPatchy"
    # Linux and other Unix-like systems
    return Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "matchypatchy"


def _read_yml(path):
    """Parse a models.yml; return a dict, or None if missing or invalid."""
    if not path.exists():
        logger.debug("%s not found", path)
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception as e:
        logger.warning("Could not read %s: %s", path, e)
        return None
    return data if isinstance(data, dict) else None


def _version(text):
    """
    A version string (eg. "1.2.0") as a tuple of numbers to compare, None if it isn't one

    Used by load_yml for each model's min_matchypatchy and max_matchypatchy, and
    for this release's own version. Kept separate because the same parsing is
    needed for every model, and a plain string comparison gets "1.10.0" < "1.9.0" wrong.
    """
    try:
        return tuple(int(part) for part in str(text).split("."))
    except ValueError:
        return None


def update_model_yml():
    """
    Download the latest models.yml from the remote URL and save it locally

    Only saved when it has this release's SCHEMA and a higher VERSION than the copy
    in use, so editing the file on Box without bumping VERSION changes nothing.
    Returns True if it was saved.
    """
    dest = user_data_dir() / "models.yml"
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        r = httpx.get(MODELS_YML_URL, timeout=10, follow_redirects=True)
        r.raise_for_status()
        remote = yaml.safe_load(r.content)
        if not isinstance(remote, dict):
            raise ValueError("downloaded file is not a YAML mapping")
        if remote.get("SCHEMA") != SCHEMA:
            logger.info("models.yml on the server has schema %s, this release reads schema %s",
                        remote.get("SCHEMA"), SCHEMA)
            return False
        local_version = load_yml().get("VERSION") or 0
        if (remote.get("VERSION") or 0) <= local_version:
            logger.info("models.yml is up to date (version %s)", local_version)
            return False

        fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".tmp")
        with os.fdopen(fd, "wb") as f:
            f.write(r.content)
        os.replace(tmp, dest)
        tmp = None
        return True
    except Exception as e:
        logger.warning("models.yml update failed, using existing copy: %s", e)
        return False
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)

def load_yml():
    """
    Return the user's downloaded models.yml if usable, else the bundled one

    The downloaded copy is only used when it has this release's SCHEMA and a
    VERSION at least the bundled one's, so a copy downloaded before updating
    MatchyPatchy doesn't replace the newer one it ships with.

    MODELS only holds the models this release can use: those whose optional
    min_matchypatchy / max_matchypatchy range includes this release.
    """
    bundled = _read_yml(asset_path("models.yml"))
    downloaded = _read_yml(user_data_dir() / "models.yml")
    if downloaded and (downloaded.get("SCHEMA") != SCHEMA
                       or (bundled and (downloaded.get("VERSION") or 0) < (bundled.get("VERSION") or 0))):
        logger.debug("Ignoring downloaded models.yml (schema %s, version %s)",
                     downloaded.get("SCHEMA"), downloaded.get("VERSION"))
        downloaded = None
    data = downloaded or bundled
    if not data:
        raise RuntimeError("No valid models.yml found (user or bundled)")

    release = _version(__version__)
    usable = {}
    for key, spec in (data.get("MODELS") or {}).items():
        low = _version(spec.get("min_matchypatchy") or "0")
        high = _version(spec.get("max_matchypatchy")) if spec.get("max_matchypatchy") else release
        if low is not None and high is not None and low <= release <= high:
            usable[key] = spec
    return {**data, "MODELS": usable}


def load_model(key=None):
    """Return the full models config, or a specific key."""
    cfg = load_yml()
    return cfg[key] if key else cfg


def is_valid_reid_model(basename):
    """Checks if given basename is a valid reid model"""
    return load_model('MODELS').get(basename, {}).get('kind') == 'reid'


def _as_list(value):
    """models.yml lists file names / urls, a single one may be a plain string"""
    return [value] if isinstance(value, str) else list(value)


def get_path(ML_DIR, key, models=None):
    """
    Path to the ML model's main (first) file in ML_DIR, None if not downloaded

    A model is only usable when all of its files are present (eg. a .onnx and
    its .onnx.data), so an interrupted download doesn't count as downloaded

    models: the MODELS dict from models.yml, pass it in to avoid re-reading the yml
    """
    if key is None:
        return None
    if models is None:
        models = load_model('MODELS')
    # a project's saved model can be one this release no longer lists
    if key not in models:
        return None
    paths = [Path(ML_DIR) / name for name in _as_list(models[key]['files'])]
    if paths and all(path.exists() for path in paths):
        return paths[0]
    return None


def get_model_params(key):
    """
    Return the model parameters for a given model key, or None if not specified.
    """
    if key is None:
        return None, None
    spec = load_model('MODELS')[key]
    resize = spec.get('resize')
    mean, std = spec.get('mean'), spec.get('std')
    # Null mean/std in models.yml: plain [0, 1] scaling (animl's normalize=True).
    # A dict holding None values would reach animl's reshape and fail every image.
    if mean is None or std is None:
        normalize = True
    else:
        normalize = {"mean": mean, "std": std}

    return resize, normalize


def downloaded_models(ML_DIR, models=None):
    """Models whose files are all downloaded, {key: path to the main file}"""
    if models is None:
        models = load_model('MODELS')
    found = {}
    for key in models:
        path = get_path(ML_DIR, key, models)
        if path is not None:
            found[key] = path
    return found


def delete(ML_DIR, key):
    """Deletes ML model from ML_DIR"""
    path = get_path(ML_DIR, key)
    if path:
        path.unlink()


# ==============================================================================
# VIEWPOINT
# ==============================================================================

# Compare view viewpoint toggle positions
VIEWPOINT_TOGGLE = {0: 'Left', 1: 'Any', 2: 'Right'}


def viewpoint_value(label):
    """
    Stored viewpoint value for a viewpoint label (eg. 'Left'), None if not a model class

    Stored values are viewpoint model classes, labelled in models.yml VIEWPOINTS
    (eg. '0': Left, '1': Right), so filtering by side must go through the labels
    """
    for value, name in load_model('VIEWPOINTS').items():
        if name == label and value.isdigit():
            return int(value)
    return None


def toggle_viewpoint_value(selected):
    """Stored viewpoint value for a compare view toggle position, None for Any"""
    return viewpoint_value(VIEWPOINT_TOGGLE.get(selected))

