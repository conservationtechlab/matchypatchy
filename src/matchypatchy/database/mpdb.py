'''
Class Definition for MatchyPatchyDB
'''
import datetime
import logging
from typing import Optional
import sqlite3
import threading
from pathlib import Path
from random import randrange

import chromadb
from chromadb.config import Settings
import numpy as np
import pandas as pd

from matchypatchy.database.setup import (setup_database, setup_chromadb, migrate_database,
                                         schema_signature, expected_schema_signature, SCHEMA_VERSION,
                                         KEY_COLLECTION, emb_collection, emb_collection_name, emb_model_key,
                                         is_emb_collection)
from matchypatchy.database.location import TZ_CONVERT_DICT
from matchypatchy.database.media import emb_sql, filepath_sql


logger = logging.getLogger(__name__)

# sqlite3 binds numpy numbers, eg. ids read from a DataFrame, as blobs that
# never equal an INTEGER column; bind them as Python numbers instead
for _numpy_type in (np.int8, np.int16, np.int32, np.int64, np.uint8, np.uint16, np.uint32, np.uint64):
    sqlite3.register_adapter(_numpy_type, int)
for _numpy_type in (np.float16, np.float32, np.float64):
    sqlite3.register_adapter(_numpy_type, float)
sqlite3.register_adapter(np.bool_, bool)


def parse_timestamps(timestamps):
    """
    Parse media timestamps for export, which may be in mixed formats

    CSV import stores the timestamp text as typed and folder import stores ISO.
    Text that can't be parsed is kept as it is rather than blanked.
    """
    parsed = pd.to_datetime(timestamps, format='mixed', errors='coerce')
    # EXIF style, eg. 2024:01:01 00:00:00
    failed = parsed.isna()
    parsed[failed] = pd.to_datetime(timestamps[failed], format='%Y:%m:%d %H:%M:%S', errors='coerce')
    # missing timestamps are stored as text by add_media
    blank = timestamps.isna() | timestamps.astype(str).str.strip().isin(['', 'None', 'nan', 'NaT'])
    unparsed = parsed.isna() & ~blank
    if unparsed.any():
        return parsed.astype(object).where(~unparsed, timestamps)
    return parsed


# rois removed by a delete from each table, given the delete's condition
# their embeddings live in chroma, which the sqlite cascade doesn't reach
_MEDIA_OF = {
    "media": "{cond}",
    "station": "station_id IN (SELECT id FROM station WHERE {cond})",
    "survey": "station_id IN (SELECT id FROM station WHERE survey_id IN (SELECT id FROM survey WHERE {cond}))",
    "uploads": "base_dir_id IN (SELECT id FROM uploads WHERE {cond})",
}
CASCADING_ROIS = {
    "roi": "SELECT id FROM roi WHERE {cond}",
    **{table: f"SELECT id FROM roi WHERE media_id IN (SELECT id FROM media WHERE {media_cond})"
       for table, media_cond in _MEDIA_OF.items()},
}


# tables the gui keeps lists of (Home's surveys, the filter bars, the media table's
# names); writes to them are reported to change listeners. media and roi writes are
# not, an import makes thousands of them
REPORTED_TABLES = ("region", "survey", "station", "camera", "individual")
# sqlite's limit on variables in one statement; a chroma query binds about one per neighbor returned
CHROMA_MAX_SQL_VARIABLES = 32766
# reported tables that a delete from a table also removes rows from (or unlinks, for region)
CASCADES = {"region": ("survey",), "survey": ("station", "camera"), "station": ("camera",)}


class MatchyPatchyDB():
    """
    Class representing the MatchyPatchy database

    Manages thread-local SQLite and ChromaDB connections.
    Handles table insertion and retrieval operations.
    """
    def __init__(self, DB_PATH):
        self.filepath = Path(DB_PATH) / 'matchypatchy.db'
        self.chroma_filepath = Path(DB_PATH) / 'emb.db'
        self.local = threading.local()  # Thread-local storage
        self._change_listeners = []  # called with a table name after it is written to
        # Re-ID model whose embeddings knn and similarity use, see set_emb_model
        self.emb_model = emb_model_key(None)

        db_exists = self.filepath.is_file()
        chroma_exists = self.chroma_filepath.is_dir()

        # load existing databases if they exist
        if db_exists and chroma_exists:
            try:
                # initialize
                self.db  # Trigger property initialization
                self.chroma  # Trigger property initialization
                self.chroma.get_collection(name=KEY_COLLECTION)  # not a MatchyPatchy database without it
                # upgrade outdated schemas, then check key
                if self.migrate():
                    self.key = self.validate()
                else:
                    self.key = False
                if self.key:
                    self.prune_orphan_embeddings()
                    self.sync_roi_embeddings()
            # not a MatchyPatchy database, eg. no embedding collection or not an sqlite file
            except Exception as e:
                logger.error(f"Could not open database at {DB_PATH}: {e}", exc_info=True)
                self.close()
                self.key = False
        # only one of the pair exists, creating the other would pair existing data with a new key
        elif db_exists or chroma_exists:
            missing = self.chroma_filepath if db_exists else self.filepath
            logger.error(f"Incomplete database at {DB_PATH}, {missing} is missing.")
            self.key = False
        # initialize new databases
        else:
            self.key = f'{randrange(1, 10 ** 5):05}'
            self._setup_new_databases()

    def _setup_new_databases(self):
        """Helper to set up new databases (uses thread-local db via property)"""
        logger.info("Setting up new databases")
        logger.info(f"Database file path: {self.filepath}")
        logger.info(f"Chroma database file path: {self.chroma_filepath}")
        logger.info(f"Using key: {self.key}")
        # setup new databases
        setup_database(self.key, self.filepath)
        self.chroma = setup_chromadb(self.key, self.chroma_filepath)
        # add default region and survey
        timezone = str(datetime.datetime.now().astimezone().tzname())
        timezone = TZ_CONVERT_DICT.get(timezone, timezone)
        region_id = self.add_region("Default Region", timezone)
        self.add_survey("Default Survey", region_id, None, None)

    @property
    def db(self):
        """Get or create a connection for the current thread"""
        if not hasattr(self.local, 'db') or self.local.db is None:
            self.local.db = sqlite3.connect(self.filepath)
            self.local.db.execute("PRAGMA foreign_keys = ON")
        return self.local.db

    @property
    def chroma(self):
        """Get or create a Chroma client for the current thread"""
        if not hasattr(self.local, 'chroma') or self.local.chroma is None:
            self.local.chroma = chromadb.PersistentClient(str(self.chroma_filepath),
                                                          settings=Settings(anonymized_telemetry=False))
        return self.local.chroma

    @chroma.setter
    def chroma(self, value):
        """Store a Chroma client in thread-local storage"""
        self.local.chroma = value

    @property
    def collection(self):
        """Embedding collection of the active Re-ID model (self.emb_model) for the current thread"""
        name = emb_collection_name(self.emb_model)
        if getattr(self.local, 'collection', None) is None or self.local.collection.name != name:
            self.local.collection = emb_collection(self.chroma, self.key, self.emb_model)
        return self.local.collection

    def close(self):
        """Close database and Chroma connections"""
        if hasattr(self.local, 'db') and self.local.db is not None:
            self.local.db.close()
            self.local.db = None
        if hasattr(self.local, 'chroma') and self.local.chroma is not None:
            self.local.chroma = None
        if hasattr(self.local, 'collection') and self.local.collection is not None:
            self.local.collection = None

    def retrieve_key(self):
        """Retrieve key from both databases to confirm match"""
        cursor = self.db.cursor()
        cursor.execute("SELECT mp_version, key FROM metadata WHERE id=1;")
        db_build_version, mpkey = cursor.fetchone()

        collection = self.chroma.get_collection(name=KEY_COLLECTION)
        chroma_key = collection.metadata['key']

        return db_build_version, mpkey, chroma_key

    def info(self):
        """Get current counts of media and roi in database"""
        cursor = self.db.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
        tables = cursor.fetchall()
        logger.info(tables)
        cursor.execute("SELECT COUNT(id) FROM media")
        media = cursor.fetchone()[0]
        print(f"Media: {media}")
        logger.info(f"Media: {media}")
        cursor.execute("SELECT COUNT(id) FROM roi;")
        roi = cursor.fetchone()[0]
        print(f"ROI: {roi}")
        logger.info(f"ROI: {roi}")

    def migrate(self):
        """Upgrade the database schema if it was built by an older version, return False if it cannot be used"""
        try:
            version = migrate_database(self.db, self.filepath)
        except Exception as e:
            logger.error(f"Failed to migrate database schema: {e}", exc_info=True)
            return False
        if version > SCHEMA_VERSION:
            logger.error(f"Database schema version {version} is newer than supported version {SCHEMA_VERSION}. "
                              f"Please update MatchyPatchy.")
            return False
        return True

    def validate(self):
        """Confirm that the database schema matches expected schema"""
        match_schema = (schema_signature(self.db) == expected_schema_signature())

        # Check that the database build version and key match
        cursor = self.db.cursor()
        try:
            metadata = cursor.execute("SELECT mp_version, key FROM metadata WHERE id=1;").fetchone()
        except sqlite3.OperationalError:
            metadata = None  # no metadata table
        if metadata is None:
            logger.error("Selected DB is not a MatchyPatchy database, metadata is missing.")
            return False
        db_build_version, mpkey = metadata
        chroma_key = self.chroma.get_collection(name=KEY_COLLECTION).metadata['key']

        if match_schema:
            # confirm databases match
            if mpkey == chroma_key:
                return mpkey

            logger.error("Key mismatch for Image DB and Emb DB.")
            return False
        else:
            logger.error(f"Schema of selected DB invalid. Database was built with MatchyPatchy version "
                              f"{db_build_version} and does not match the expected schema version {SCHEMA_VERSION}.")
            return False

    def add_change_listener(self, listener):
        """
        Call listener(table) after each committed write to a reported table

        Project uses this to turn writes into its data_changed signal. Listeners
        run in the thread that wrote, which may be an import thread.
        """
        self._change_listeners.append(listener)

    def _changed(self, table, cascade=False):
        """
        Tell the change listeners about a write to table, and with cascade the tables it cascades to

        Called by each write method after its commit; delete and clear pass
        cascade, since removing rows also removes or unlinks rows elsewhere.
        Unreported tables are ignored.
        """
        for changed in (table, *(CASCADES.get(table, ()) if cascade else ())):
            if changed in REPORTED_TABLES:
                for listener in self._change_listeners:
                    listener(changed)

    def query(self, sql, params=(), quiet=True):
        """
        Run one SQL statement with its values bound as parameters, return its rows

        For the named functions in matchypatchy.database, which pass values as
        params instead of formatting them into the SQL. Returns None and logs if
        the statement fails. Set quiet=False to print the statement and params
        when debugging.
        """
        try:
            if not quiet:
                print(sql, params)
            cursor = self.db.execute(sql, params)
            rows = cursor.fetchall()
            self.db.commit()
            return rows
        except sqlite3.Error as error:
            logger.error(f"Failed query {sql} with {params}: {error}")
            return None

    def run_user_sql(self, command, quiet=True):
        """
        Run SQL typed by the user, return its rows

        Called by the Database Command box in advanced settings (ConfigPopup.command).
        The statement is arbitrary, so it can't bind params and may write to any table:
        every listed table is reported changed. Code should use query() instead, which
        binds values and doesn't send change notifications for reads.
        """
        try:
            if not quiet:
                print(command)
            cursor = self.db.cursor()
            cursor.execute(command)
            logger.info(f"Executed command: {command}")
            rows = cursor.fetchall()
            self.db.commit()
            # any table may have changed
            for table in REPORTED_TABLES:
                self._changed(table)
            return rows
        except sqlite3.OperationalError as error:
            if not quiet:
                print(f"DEBUG: Operational error executing command: {error}")
            logger.error(f"Operational error executing command: {error}")
            return None
        except sqlite3.Error as error:
            if not quiet:
                print(f"DEBUG: Failed to execute command: {error}")
            logger.error(f"Failed to execute command: {error}")
            return None

    # INSERT -------------------------------------------------------------------
    def add_survey(self, name: str, region_id: int, year_start: int, year_end: int):
        """
        Add a survey with
            - name (str) Not Null
            - region_id (int)
            - year_start (int)
            - year_end (int)
        """
        try:
            cursor = self.db.cursor()
            command = """INSERT INTO survey
                        (name, region_id, year_start, year_end)
                        VALUES (?, ?, ?, ?);"""
            data_tuple = (name, region_id, year_start, year_end)
            cursor.execute(command, data_tuple)
            survey_id = cursor.lastrowid
            self.db.commit()
            self._changed("survey")
            logger.info(f"Added survey: {name} with region_id: {region_id}, year_start: {year_start}, year_end: {year_end}")
            return survey_id
        except sqlite3.Error as error:
            logger.error(f"Failed to add survey: {error}")
            return None

    def add_region(self, name: str, timezone: str):
        """
        Add a region with
            - name (str) Not Null
            - timezone (str) Optional
        """
        if timezone is None:
            timezone = str(datetime.datetime.now().astimezone().tzname())
            timezone = TZ_CONVERT_DICT.get(timezone, timezone)
        try:
            cursor = self.db.cursor()
            command = """INSERT INTO region (name, timezone) VALUES (?, ?);"""
            data_tuple = (name, timezone)
            cursor.execute(command, data_tuple)
            region_id = cursor.lastrowid
            self.db.commit()
            self._changed("region")
            logger.info(f"Added region: {name} with timezone: {timezone}")
            return region_id
        except sqlite3.Error as error:
            logger.error(f"Failed to add region: {error}")
            return None

    def add_station(self, name: str, lat: float, long: float, survey_id: int):
        """
        Add a station with
            - name (str) NOT NULL
            - lat (float): latitude
            - long (float): longitude
            - survey_id (int) NOT NULL
        """
        try:
            cursor = self.db.cursor()
            command = """INSERT INTO station
                        (name, lat, long, survey_id)
                        VALUES (?, ?, ?, ?);"""
            data_tuple = (name, lat, long, survey_id)
            cursor.execute(command, data_tuple)
            station_id = cursor.lastrowid
            self.db.commit()
            self._changed("station")
            logger.info(f"Added station: {name} with lat: {lat}, long: {long}, survey_id: {survey_id}")
            return station_id
        except sqlite3.Error as error:
            logger.error(f"Failed to add station: {error}")
            return None

    def add_individual(self, name: str, sex: Optional[str] = None):
        """
        Add an individual with
            - name (str)
            - sex (str)
        """
        try:
            cursor = self.db.cursor()
            command = """INSERT INTO individual
                        (name, sex)
                        VALUES (?, ?);"""
            data_tuple = (str(name), sex)
            cursor.execute(command, data_tuple)
            individual_id = cursor.lastrowid
            self.db.commit()
            self._changed("individual")
            logger.info(f"Added individual: {name} with sex: {sex}")
            return individual_id
        except sqlite3.Error as error:
            logger.error(f"Failed to add individual: {error}")
            return None

    def add_upload(self, base_dir: str):
        """
        Add an upload with:
            - base_dir (str) NOT NULL
        """
        try:
            cursor = self.db.cursor()
            command = """INSERT INTO uploads (base_dir) VALUES (?);"""
            data_tuple = (str(base_dir),)
            cursor.execute(command, data_tuple)
            upload_id = cursor.lastrowid
            self.db.commit()
            logger.info(f"Added upload with base_dir: {base_dir}")
            return upload_id
        except sqlite3.Error as error:
            logger.error(f"Failed to add upload: {error}")
            return None

    def add_media(self,
                  base_dir_id: int,
                  relative_path: str,
                  sha256: str,
                  ext: str,
                  timestamp: str,
                  station_id: int,
                  camera_id: Optional[int] = None,
                  sequence_id: Optional[int] = None,
                  external_id: Optional[int] = None,
                  comment: Optional[str] = None,
                  commit: bool = True,
                  quiet: bool = True):
        """
        Media has 11 attributes not including id, detection_done starts at 0:
            id INTEGER PRIMARY KEY,
            base_dir_id INTEGER NOT NULL,
            relative_path TEXT NOT NULL, (unique within base_dir_id)
            sha256 TEXT UNIQUE NOT NULL,
            ext TEXT NOT NULL,
            timestamp TEXT NOT NULL,
            station_id INTEGER NOT NULL,
            camera_id INTEGER,
            sequence_id INTEGER,
            external_id INTEGER,
            comment TEXT,
            detection_done INTEGER NOT NULL DEFAULT 0,

        Returns the new media id, "duplicate_hash" if the file (same sha256) is
        already in the database, "duplicate_path" if a different file is already
        stored at this path, or None on any other error
        """
        try:
            cursor = self.db.cursor()
            command = """INSERT INTO media
                        (base_dir_id, relative_path, sha256, ext, timestamp, station_id,
                        camera_id, sequence_id, external_id, comment)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);"""
            data_tuple = (int(base_dir_id),
                          str(relative_path),
                          str(sha256),
                          str(ext),
                          str(timestamp),
                          int(station_id),
                          camera_id,
                          sequence_id,
                          external_id,
                          comment)
            if not quiet:
                print(f"DEBUG: Executing SQL command: {command} with data: {data_tuple}")
            cursor.execute(command, data_tuple)
            media_id = cursor.lastrowid
            if commit:
                self.db.commit()
            return media_id

        # filepath already exists
        except sqlite3.IntegrityError as error:
            if not quiet:
                print(f"DEBUG: IntegrityError caught: {error}")
            # unique (base_dir_id, relative_path) or sha256
            # sqlite names only the first constraint that failed, so re-adding the same file
            # reports the path, check the hash to tell it apart from a new file at that path
            if ('UNIQUE constraint failed: media.base_dir_id, media.relative_path' in error.args[0]
                    or 'UNIQUE constraint failed: media.sha256' in error.args[0]):
                cursor.execute("SELECT 1 FROM media WHERE sha256 = ?;", (str(sha256),))
                if cursor.fetchone():
                    logger.error(f"Failed to add {relative_path}, file is a duplicate.")
                    return "duplicate_hash"
                logger.error(f"Failed to add {relative_path}, a different file already exists at this path.")
                return "duplicate_path"
            # eg. foreign key or not null constraint
            logger.error(f"Failed to add {relative_path}: {error}")
            return None

        except sqlite3.Error as error:
            if not quiet:
                print(f"Failed to add media: {error}")
            logger.error(f"Failed to add media: {error}")
            return None

    def mark_detection_done(self, media_ids, commit=True):
        """Record that media have been through detection, so later processing skips them"""
        media_ids = [int(media_id) for media_id in media_ids]
        if not media_ids:
            return True
        try:
            placeholders = ", ".join("?" * len(media_ids))
            self.db.execute(f"UPDATE media SET detection_done = 1 WHERE id IN ({placeholders});", media_ids)
            if commit:
                self.db.commit()
            return True
        except sqlite3.Error as error:
            logger.error(f"Failed to mark {len(media_ids)} media as detected: {error}")
            return False

    def add_roi(self,
                media_id: int,
                frame: int,
                bbox_x: float, bbox_y: float, bbox_w: float, bbox_h: float,
                viewpoint: Optional[str] = None,
                reviewed: int = 0,
                favorite: int = 0,
                individual_id: Optional[int] = None,
                commit: bool = True,
                quiet: bool = True):
        """
        Add a roi with:
            - media_id (int) NOT NULL
            - frame (int) NOT NULL
            - bbox_x (float) NOT NULL
            - bbox_y (float) NOT NULL
            - bbox_w (float) NOT NULL
            - bbox_h (float) NOT NULL
            - viewpoint (int)
            - reviewed (int) NOT NULL
            - favorite (int) NOT NULL
            - individual_id (int) references individual(id)

        Its embeddings are recorded in roi_embedding by add_emb.
        """
        try:
            cursor = self.db.cursor()
            command = """INSERT INTO roi
                        (media_id, frame, bbox_x, bbox_y, bbox_w, bbox_h,
                         viewpoint, reviewed, favorite, individual_id)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);"""
            data_tuple = (int(media_id),
                          int(frame),
                          float(round(bbox_x, 4)),
                          float(round(bbox_y, 4)),
                          float(round(bbox_w, 4)),
                          float(round(bbox_h, 4)),
                          viewpoint,
                          int(reviewed),
                          int(favorite),
                          individual_id)
            if not quiet:
                print(f"Executing SQL command: {command} with data: {data_tuple}")
            cursor.execute(command, data_tuple)
            roi_id = cursor.lastrowid
            if commit:
                self.db.commit()
            return roi_id
        except sqlite3.Error as error:
            if not quiet:
                print(f"Failed to add roi for media: {media_id}. {error}")
            logger.error(f"Failed to add roi for media: {media_id}. {error}")
            return None

    def add_sequence(self):
        """Increase sequence counter table, return value"""
        try:
            cursor = self.db.cursor()
            command = """INSERT INTO sequence DEFAULT VALUES;"""
            cursor.execute(command)
            sequence_id = cursor.lastrowid
            self.db.commit()
            return sequence_id
        except sqlite3.Error as error:
            logger.error(f"Failed to add sequence: {error}")
            return None

    def add_camera(self, name: str, station_id: int):
        """
        Add a camera with:
            - name (str) NOT NULL
            - station_id (int) NOT NULL
        """
        try:
            cursor = self.db.cursor()
            command = """INSERT INTO camera (name, station_id) VALUES (?, ?);"""
            data_tuple = (name, station_id)
            cursor.execute(command, data_tuple)
            camera_id = cursor.lastrowid
            self.db.commit()
            self._changed("camera")
            return camera_id
        except sqlite3.Error as error:
            logger.error(f"Failed to add camera: {error}")
            return None

    def add_thumbnail(self, table, fid, filepath, commit=True):
        """Add a thumbnail entry to media_thumbnails or roi_thumbnails table

        Args:
            - table (str): "media" or "roi"
            - fid (int): id of media or roi
            - filepath (str): path to thumbnail image
        """
        try:
            cursor = self.db.cursor()
            command = f"""INSERT INTO {table}_thumbnails (fid, filepath) VALUES (?, ?);"""
            data_tuple = (fid, filepath)
            cursor.execute(command, data_tuple)
            thumbnail_id = cursor.lastrowid
            if commit:
                self.db.commit()
            return thumbnail_id

        # filepath already exists
        except sqlite3.IntegrityError as error:
            if 'UNIQUE constraint failed: media_thumbnails.fid' in error.args[0]:
                logger.error("Failed to add thumbnail, already exists in database.")
                return "duplicate_error"
            if 'UNIQUE constraint failed: roi_thumbnails.fid' in error.args[0]:
                logger.error("Failed to add thumbnail, already exists in database.")
                return "duplicate_error"
            logger.error(f"Failed to add thumbnail: {error}")
            return None
        # handle other sqlite3 errors
        except sqlite3.Error as error:
            logger.error(f"Failed to add thumbnail: {error}")
            return None

    def copy(self, table, row_id: int):
        """Copy a row from a table by id"""
        # TODO: broken, always fails. SELECT * copies the id column (primary key conflict), and media
        # also has UNIQUE relative_path and sha256. Only caller is DisplayMedia.duplicate, whose button
        # is currently never enabled. Decide what duplicating media should mean before fixing.
        try:
            cursor = self.db.cursor()
            row_id = int(row_id)
            command = f"""INSERT INTO {table} SELECT * FROM {table} WHERE id={row_id};"""
            cursor.execute(command)
            new_id = cursor.lastrowid
            self.db.commit()
            return new_id
        except sqlite3.Error as error:
            logger.error(f"Failed to copy row: {error}")
            return None

    # EDIT ---------------------------------------------------------------------
    def edit_row(self, table: str, row_id: int, replace: dict, allow_none=False, quiet=True):
        """
        Edit a row in place

        Args
            - table (str):
            - row_id (int):
            - replace (dict): column:value captures to update
            - allow_none (bool): if True, allows replacing with None
            - quiet (bool): if False, prints the executed command
        """
        # nothing to change, an empty SET clause is invalid SQL
        if not replace:
            return True
        try:
            cursor = self.db.cursor()
            set_clauses = []
            params = []
            for key, value in replace.items():
                if value in (None, ''):
                    if allow_none:
                        set_clauses.append(f"{key}=NULL")
                    else:
                        logger.error(f"Failed to update table {table}, value illegal for key '{key}': {value}")
                        return False
                else:
                    # bind values as parameters instead of interpolating them into
                    # the SQL string, so values containing quotes (e.g. "O'Brien")
                    # don't produce invalid/unsafe SQL
                    set_clauses.append(f"{key}=?")
                    params.append(value)

            replace_values = ",".join(set_clauses)

            command = f"UPDATE {table} SET {replace_values} WHERE id=?"
            row_id = int(row_id)
            params.append(row_id)
            if not quiet:
                print(command, params)
            cursor.execute(command, params)
            self.db.commit()
            self._changed(table)
            return True
        except sqlite3.Error as error:
            logger.error(f"Failed to update table: {error}")
            return False

    def batch_edit(self, table: str, updates: dict, allow_none=False, quiet=True):
        """
        Batch edit multiple rows in a table

        Args
            - table (str): table name
            - updates (dict): dictionary of row_id: {column: value} updates
            - quiet (bool): if False, prints the executed commands
        """
        # build and validate every statement before touching the database,
        # so an illegal value can't leave a partially applied batch
        statements = []
        for row_id, replace in updates.items():
            # nothing to change for this row, an empty SET clause is invalid SQL
            if not replace:
                continue
            set_clauses = []
            params = []
            for key, value in replace.items():
                if value in (None, ''):
                    if allow_none:
                        set_clauses.append(f"{key}=NULL")
                    else:
                        logger.error(f"Failed to update table {table}, value illegal for key '{key}': {value}")
                        return False
                else:
                    # bind values as parameters instead of interpolating them into
                    # the SQL string, so values containing quotes don't produce
                    # invalid/unsafe SQL
                    set_clauses.append(f"{key}=?")
                    params.append(value)

            replace_values = ",".join(set_clauses)
            command = f"UPDATE {table} SET {replace_values} WHERE id=?"
            params.append(int(row_id))
            statements.append((command, params))

        try:
            # sqlite3 opens a transaction implicitly on the first UPDATE
            cursor = self.db.cursor()
            for command, params in statements:
                if not quiet:
                    print(command, params)
                cursor.execute(command, params)
            self.db.commit()
            self._changed(table)
            return True
        except sqlite3.Error as error:
            self.db.rollback()
            logger.error(f"Failed batch update on table {table}: {error}")
            return False

    def batch_update_thumbnails(self, table, id_column, batch_updates):
        """
        Batch update multiple thumbnail entries.
        batch_updates: {id: {column: value, ...}, ...}
        """
        if not batch_updates:
            return

        try:
            # Simple approach: execute individual UPDATEs in a transaction
            # (sqlite3 opens it implicitly on the first INSERT)
            cursor = self.db.cursor()

            for row_id, changes in batch_updates.items():
                # Add the ID to the changes
                all_columns = {id_column: row_id, **changes}

                columns = ', '.join(all_columns.keys())
                placeholders = ', '.join('?' * len(all_columns))
                values = list(all_columns.values())

                query = f"INSERT OR REPLACE INTO {table} ({columns}) VALUES ({placeholders})"
                cursor.execute(query, values)

            self.db.commit()
            logger.info(f"Updated {len(batch_updates)} thumbnail entries in {table}")
            return True
        except Exception as e:
            self.db.rollback()
            logger.error(f"Error batch updating {table}: {e}")
            return False

    def select(self, table: str, columns: str = "*", row_cond: Optional[str] = None, params=(), quiet=True):
        """
        Select columns based on optional row_cond
        Returns each row as a tuple

        Args
            - table (str): table name
            - columns (str): columns to select, default "*"
            - row_cond (str): optional condition for WHERE clause, with ? for each of params
            - params: values bound to the ? in row_cond
            - quiet (bool): if False, prints the executed command
        """
        try:
            cursor = self.db.cursor()
            if row_cond is not None:
                command = f'SELECT {columns} FROM {table} WHERE {row_cond};'
            else:
                command = f'SELECT {columns} FROM {table};'
            if not quiet:
                print(command, params)
            cursor.execute(command, params)
            rows = cursor.fetchall()
            return rows
        except sqlite3.Error as error:
            logger.error(f"Failed fetch on {table}: {error}")
            return None

    def select_join(self, table, join_table, join_cond, columns="*", row_cond: Optional[str] = None,
                    params=(), quiet=True):
        """
        Select columns based on optional row_cond with inner join of join_table
        Returns each row as a tuple

        Args
            - table (str): main table name
            - join_table (str): table to join
            - join_cond (str): condition for JOIN clause
            - columns (str): columns to select, default "*"
            - row_cond (str): optional condition for WHERE clause, with ? for each of params
            - params: values bound to the ? in row_cond
            - quiet (bool): if False, prints the executed command
        """
        try:
            cursor = self.db.cursor()
            if row_cond is not None:
                command = f'SELECT {columns} FROM {table} INNER JOIN {join_table} ON {join_cond} WHERE {row_cond};'
            else:
                command = f'SELECT {columns} FROM {table} INNER JOIN {join_table} ON {join_cond};'
            if not quiet:
                print(command, params)
            cursor.execute(command, params)
            column_names = [description[0] for description in cursor.description]
            rows = cursor.fetchall()  # returns in tuple
            return rows, column_names
        except sqlite3.Error as error:
            logger.error(f"Failed fetch on {table} with join on {join_table}: {error}")
            return None, None

    def get_media_with_filepath(self, row_cond: Optional[str] = None, params=()):
        """
        Get media along with its full file path based on an optional row condition.

        Args
            - row_cond (str): optional condition for WHERE clause, with ? for each of params
            - params: values bound to the ? in row_cond

        Returns
            - rows (list of tuples): fetched rows
            - column_names (list of str): column names
        """
        try:
            cursor = self.db.cursor()
            command = f"""SELECT m.*, {filepath_sql('u.base_dir', 'm.relative_path')} AS filepath
                          FROM media m
                          LEFT JOIN uploads u ON m.base_dir_id = u.id"""
            if row_cond is not None:
                command += f" WHERE {row_cond}"
            command += ";"
            cursor.execute(command, params)
            column_names = [description[0] for description in cursor.description]
            rows = cursor.fetchall()  # returns in tuple
            return rows, column_names
        except sqlite3.Error as error:
            logger.error(f"Failed get_media_with_filepath fetch: {error}")
            return None, None

    def all_media(self, row_cond: Optional[str] = None, params=()):
        """
        Return joined roi and media info for Media Table

        Args
            - row_cond (str): optional condition for WHERE clause, with ? for each of params
            - params: values bound to the ? in row_cond

        emb is 1 for rois with an embedding from the active Re-ID model (self.emb_model)
        """
        try:
            cursor = self.db.cursor()
            columns = f"""roi.id, frame, bbox_x ,bbox_y, bbox_w, bbox_h, viewpoint, reviewed,
                        roi.media_id, roi.individual_id, {emb_sql('roi.id')} AS emb, base_dir_id, relative_path, ext, timestamp,
                        station_id, sequence_id, camera_id, external_id, comment, favorite, name, sex,
                        {filepath_sql('uploads.base_dir', 'media.relative_path')} AS filepath"""
            if row_cond:
                command = f"""SELECT {columns} FROM roi
                            INNER JOIN media ON roi.media_id = media.id
                            LEFT JOIN uploads ON media.base_dir_id = uploads.id
                            LEFT JOIN individual ON roi.individual_id = individual.id
                            WHERE {row_cond};"""
            else:
                command = f"""SELECT {columns} FROM roi
                            INNER JOIN media ON roi.media_id = media.id
                            LEFT JOIN uploads ON media.base_dir_id = uploads.id
                            LEFT JOIN individual ON roi.individual_id = individual.id;"""
            # emb's ? comes before row_cond's
            cursor.execute(command, (self.emb_model, *params))
            column_names = [description[0] for description in cursor.description]
            rows = cursor.fetchall()  # returns in tuple
            return rows, column_names
        except sqlite3.Error as error:
            logger.error(f"Failed all_media fetch: {error}")
            return None, None

    def get_full_path(self, media_id):
        """Get the full filepath for a given media id"""
        cursor = self.db.cursor()
        cursor.execute(f"""SELECT {filepath_sql('u.base_dir', 'm.relative_path')}
                       FROM media m
                       JOIN uploads u ON m.base_dir_id = u.id
                       WHERE m.id = ?""", (media_id,))
        return cursor.fetchone()[0]

    def update_base_dir(self, base_dir_id, new_base_dir):
        """Update the base path for a given base_dir_id"""
        try:
            cursor = self.db.cursor()
            command = 'UPDATE uploads SET base_dir=? WHERE id=?;'
            cursor.execute(command, (new_base_dir, base_dir_id))
            self.db.commit()
            logger.info(f"Updated base path for id {base_dir_id} to {new_base_dir}")
            return True
        except sqlite3.Error as error:
            logger.error(f"Failed to update base path for id {base_dir_id}: {error}")
            return False

    def stations(self, row_cond=None, params=()):
        """
        Return joined station, survey, region info

        Args
            - row_cond (str): optional condition for WHERE clause, with ? for each of params
            - params: values bound to the ? in row_cond
        """
        try:
            cursor = self.db.cursor()
            columns = """station.id, station.name, lat, long, station.survey_id, survey.name, region.name"""
            if row_cond is not None:
                command = f"""SELECT {columns} FROM station LEFT JOIN survey ON station.survey_id = survey.id
                                                LEFT JOIN region ON survey.region_id = region.id
                                                WHERE {row_cond};"""
            else:
                command = f"""SELECT {columns} FROM station LEFT JOIN survey ON station.survey_id = survey.id
                                                LEFT JOIN region ON survey.region_id = region.id;"""
            cursor.execute(command, params)
            rows = cursor.fetchall()  # returns in tuple
            # rename columns to avoid issues with '.' in column names when importing
            column_names = columns.split(", ")
            column_names = [col.replace(".", "_") for col in column_names]
            return rows, column_names
        except sqlite3.Error as error:
            logger.error(f"Failed stations fetch: {error}")
            return None, None

    def count(self, table):
        """Return the number of entries in a given table"""
        try:
            cursor = self.db.cursor()
            cursor.execute(f"SELECT COUNT(*) FROM {table}")
            row_count = cursor.fetchone()[0]
            return row_count
        except sqlite3.Error as error:
            logger.error(f"Failed to count for {table}: {error}")
            return None

    # EXPORT -------------------------------------------------------------------
    def export_data(self):
        """
        Fetch Info for Media Table
        columns = ['id', 'frame', 'bbox_x', 'bbox_y', 'bbox_w', 'bbox_h', 'viewpoint',
                   'reviewed', 'media_id', 'individual_id', 'emb', 'base_dir_id',
                   'relative_path', 'ext', 'timestamp', 'station_id', 'sequence_id',
                   'camera_id', 'external_id', 'comment', 'favorite', 'name', 'sex',
                   'filepath', 'station_name', 'lat', 'long', 'station_survey_id',
                   'survey_name', 'region_name', 'camera_name']
        """
        media, column_names = self.all_media()
        rois = pd.DataFrame(media, columns=column_names)
        if not rois.empty:
            # convert viewpoint to int
            rois['viewpoint'] = pd.to_numeric(rois['viewpoint'], errors='coerce').astype('Int64')
            rois['timestamp'] = parse_timestamps(rois['timestamp'])
            # merge with stations
            stations, columns = self.stations()
            stations = pd.DataFrame(stations, columns=columns)
            export_data = pd.merge(rois, stations, on="station_id")
            # add camera name
            cameras = self.select("camera")
            if cameras:
                cameras = pd.DataFrame(cameras, columns=["camera_id", "camera_name", "station_id"])
                # same nullable type on both sides, media.camera_id is all None (object) if no media has a camera
                export_data['camera_id'] = pd.to_numeric(export_data['camera_id'], errors='coerce').astype('Int64')
                cameras['camera_id'] = cameras['camera_id'].astype('Int64')
                # left join to keep media without a camera
                export_data = pd.merge(export_data, cameras[["camera_id", "camera_name"]], on="camera_id", how="left")
            else:
                # no camera, set column to blank
                export_data['camera_name'] = None
            # replace NaN with None
            export_data = export_data.replace({float('nan'): None})
            return export_data
        else:
            return None

    # DELETE -------------------------------------------------------------------
    def delete(self, table, cond, params=()):
        """Delete entries from table matching cond, with ? in cond for each of params"""
        try:
            cursor = self.db.cursor()
            # find the rois this delete removes before they are gone
            roi_query = CASCADING_ROIS.get(table)
            roi_ids = [row[0] for row in cursor.execute(roi_query.format(cond=cond), params)] if roi_query else []
            command = f'DELETE FROM {table} WHERE {cond};'
            cursor.execute(command, params)
            self.db.commit()
            self._changed(table, cascade=True)
            logger.info(f"Deleted from {table} where {cond}")
        except sqlite3.Error as error:
            logger.error(f"Failed delete: {error}")
            return False
        # after the commit, so a failed delete keeps its embeddings
        self.delete_embs(roi_ids)
        return True

    def clear(self, table):
        """Clear a table without dropping it"""
        try:
            cursor = self.db.cursor()
            command = f'DELETE FROM {table};'
            cursor.execute(command)
            self.db.commit()
            self._changed(table, cascade=True)
            logger.info(f"Cleared table {table}")
            return True
        except sqlite3.Error as error:
            logger.error(f"Failed to clear {table}: {error}")
            return False

    # EMBEDDINGS ===============================================================
    # Each Re-ID model's embeddings live in their own collection, keyed by roi id.
    # knn and similarity use the active model's (self.emb_model), deletes reach all of them
    def set_emb_model(self, model):
        """
        Make model's embeddings the ones matching uses, None for the original (MiewID) collection

        emb_model is stored as emb_model_key(model), the name roi_embedding records the
        model under, so the emb column of roi fetches marks the rois this model has embedded.
        """
        self.emb_model = emb_model_key(model)
        self.local.collection = None

    def emb_models(self):
        """
        (model, number of rois) for every Re-ID model with embeddings, by model name

        Lists the embedding sets the match page can switch between (DisplayCompare.refresh_emb_models).
        """
        rows = self.query("SELECT model, COUNT(*) FROM roi_embedding GROUP BY model ORDER BY model;")
        return [(model, count) for model, count in rows or []]

    def emb_ids(self):
        """Ids of the rois with an embedding from the active model"""
        return {int(i) for i in self.collection.get(include=[])["ids"]}

    def _collection_model(self, collection):
        """
        Model key a collection's embeddings are recorded under in roi_embedding

        None for a collection that doesn't say, which sync_roi_embeddings then leaves alone.
        Collections record the model they were created for in their metadata, the key
        collection predates that and always holds MiewID.
        """
        if collection.name == KEY_COLLECTION:
            return emb_model_key(None)
        model = (collection.metadata or {}).get("model")
        return emb_model_key(model) if model else None

    def sync_roi_embeddings(self):
        """
        Make roi_embedding list exactly the embeddings each model's collection holds

        add_emb and delete_embs keep the two in step, this catches what they can't: a
        database migrated from the roi.emb flag, embeddings written by an older build,
        or a crash between a chroma write and its SQLite one. Called when the database
        opens, after prune_orphan_embeddings. Never stops a database opening.
        """
        try:
            roi_ids = {row[0] for row in self.db.execute("SELECT id FROM roi;")}
            expected = set()
            unknown = set()  # names of collections that don't say their model
            for collection in self._emb_collections():
                model = self._collection_model(collection)
                if model is None:
                    unknown.add(collection.name)
                    continue
                ids = {int(i) for i in collection.get(include=[])["ids"]} & roi_ids
                expected.update((roi_id, model) for roi_id in ids)
            # rows that may belong to a collection that doesn't say its model can't be checked
            recorded = {row for row in self.db.execute("SELECT roi_id, model FROM roi_embedding;")
                        if emb_collection_name(row[1]) not in unknown}
            to_add = sorted(expected - recorded)
            to_remove = sorted(recorded - expected)
            self.db.executemany("INSERT OR IGNORE INTO roi_embedding (roi_id, model) VALUES (?, ?);", to_add)
            self.db.executemany("DELETE FROM roi_embedding WHERE roi_id = ? AND model = ?;", to_remove)
            self.db.commit()
        except Exception as error:
            self.db.rollback()
            logger.error(f"Failed to sync roi embeddings with the embedding collections: {error}")
            return
        if to_add or to_remove:
            logger.info(f"Synced roi embeddings: {len(to_add)} recorded, {len(to_remove)} removed")

    def _emb_collections(self):
        """Every model's embedding collection"""
        names = [getattr(c, 'name', c) for c in self.chroma.list_collections()]
        return [self.chroma.get_collection(name=name) for name in names if is_emb_collection(name)]

    def add_emb(self, emb_id, embedding, model=None):
        """
        Add embedding to the active model's collection, or to model's when given

        Re-ID passes the model it ran, so its embeddings never land in another model's collection

        emb_id and embedding are one roi id and its embedding, or a list of roi ids and their
        embeddings (one row each); ReIDThread passes a whole batch, so it costs one add and one commit
        """
        ids = [int(i) for i in np.atleast_1d(emb_id)]
        collection = self.collection if model is None else emb_collection(self.chroma, self.key, model)
        # convert 1d (n,) array to (1, n) 2d array, chroma expects a 2d array for every add
        collection.add(embeddings=list(np.atleast_2d(embedding)), ids=[str(i) for i in ids])
        # only for a roi that exists, an embedding without one is pruned on the next open
        key = self.emb_model if model is None else emb_model_key(model)
        self.db.executemany("""INSERT OR IGNORE INTO roi_embedding (roi_id, model)
                               SELECT id, ? FROM roi WHERE id = ?;""",
                            [(key, i) for i in ids])
        self.db.commit()

    def delete_emb(self, emb_id):
        """Delete a roi's embeddings from every model's collection"""
        self.delete_embs([emb_id])

    def prune_orphan_embeddings(self):
        """
        Delete embeddings whose roi no longer exists

        Deleting a station or survey used to leave its rois' embeddings behind,
        where they take up nearest-neighbour slots. Never stops a database opening.
        """
        try:
            emb_ids = set()
            for collection in self._emb_collections():
                emb_ids.update(int(i) for i in collection.get(include=[])["ids"])
            roi_ids = {row[0] for row in self.db.execute("SELECT id FROM roi;")}
            orphans = sorted(emb_ids - roi_ids)
        except Exception as error:
            logger.error(f"Failed to check for orphaned embeddings: {error}")
            return
        if orphans:
            logger.info(f"Deleting {len(orphans)} embeddings whose roi no longer exists")
            self.delete_embs(orphans)

    def delete_embs(self, emb_ids):
        """Delete embeddings from every model's collection, ids without an embedding are ignored"""
        # chroma rejects an empty list
        if not emb_ids:
            return
        ids = [str(emb_id) for emb_id in emb_ids]
        try:
            # rows of deleted rois are already gone through the cascade, a redrawn box keeps its roi
            self.db.executemany("DELETE FROM roi_embedding WHERE roi_id = ?;", [(int(i),) for i in emb_ids])
            self.db.commit()
        except sqlite3.Error as error:
            logger.error(f"Failed to delete {len(emb_ids)} roi embedding records: {error}")
        try:
            collections = self._emb_collections()
        except Exception as error:
            logger.error(f"Failed to delete {len(emb_ids)} embeddings: {error}")
            return
        for collection in collections:
            try:
                collection.delete(ids=ids)
            except Exception as error:
                # the rois are already gone, matching skips embeddings without a roi
                logger.error(f"Failed to delete {len(emb_ids)} embeddings from {collection.name}: {error}")

    def knn(self, query_id, k=3):
        """Get k nearest neighbors of a query ROI from chroma vector database"""
        query = self.collection.get(ids=[str(query_id)], include=['embeddings'])['embeddings']
        # Check if query is empty, ie false positives
        if len(query) == 0:
            return {'ids': [[]], 'distances': [[]]}
        knn = self.collection.query(query_embeddings=query, n_results=k + 1)
        return knn

    def batch_knn(self, query_ids, k=3):
        """
        Query KNN for multiple ROI IDs at once (much faster than individual queries).
        Returns dict: {roi_id: (neighbor_ids, distances)}

        Rois without an embedding are left out. The query is split so each chroma
        call returns under CHROMA_MAX_SQL_VARIABLES neighbors in all, which chroma
        otherwise fails on ("too many SQL variables"), eg. 200 rois with k=300.
        """
        results = {}
        chunk_size = max(1, CHROMA_MAX_SQL_VARIABLES // (k + 1))
        for start in range(0, len(query_ids), chunk_size):
            chunk = list(query_ids[start:start + chunk_size])
            queries = self.collection.get(ids=[str(qid) for qid in chunk], include=['embeddings'])
            # chroma omits missing ids and does not preserve request order, so key by returned id
            embeddings = dict(zip(queries['ids'], queries['embeddings']))
            found = [roi_id for roi_id in chunk if embeddings.get(str(roi_id)) is not None]
            if not found:
                continue
            # one query for the chunk, chroma answers each embedding in order
            knn = self.collection.query(query_embeddings=[embeddings[str(roi_id)] for roi_id in found],
                                        n_results=k + 1)
            results.update({roi_id: ([int(x) for x in ids], distances)
                            for roi_id, ids, distances in zip(found, knn['ids'], knn['distances'])})
        return results

    def calculate_similarity(self, query_id, match_id):
        results1 = self.collection.get(ids=[str(query_id)], include=["embeddings"])
        results2 = self.collection.get(ids=[str(match_id)], include=["embeddings"])

        # chroma returns an empty list for ids without an embedding
        if len(results1['embeddings']) == 0 or len(results2['embeddings']) == 0:
            return None
        emb1 = results1['embeddings'][0]
        emb2 = results2['embeddings'][0]

        if emb1 is None or emb2 is None:
            return None

        dot_product = np.dot(emb1, emb2)
        norm1 = np.linalg.norm(emb1)
        norm2 = np.linalg.norm(emb2)
        similarity = dot_product / (norm1 * norm2) if norm1 != 0 and norm2 != 0 else 0
        return float(similarity)

    def batch_calculate_similarity(self, query_id, match_ids):
        """
        Calculate similarities between a query embedding and multiple match embeddings.
        Returns a dict: {match_id: similarity}
        """
        query_results = self.collection.get(ids=[str(query_id)], include=["embeddings"])
        if len(query_results['embeddings']) == 0 or query_results['embeddings'][0] is None:
            return {mid: None for mid in match_ids}
        query_emb = query_results['embeddings'][0]

        match_ids_str = [str(mid) for mid in match_ids]
        match_results = self.collection.get(ids=match_ids_str, include=["embeddings"])
        # chroma omits missing ids and does not preserve request order, so key by returned id
        match_embeddings = dict(zip(match_results['ids'], match_results['embeddings']))

        similarities = {}
        for mid in match_ids:
            emb = match_embeddings.get(str(mid))
            if emb is None:
                similarities[mid] = None
                continue
            dot_product = np.dot(query_emb, emb)
            norm1 = np.linalg.norm(query_emb)
            norm2 = np.linalg.norm(emb)
            similarity = dot_product / (norm1 * norm2) if norm1 != 0 and norm2 != 0 else 0
            similarities[mid] = float(similarity)

        return similarities

    def clear_emb(self):
        """Delete every model's embeddings and rebuild the key collection (no way to empty one)"""
        self.db.execute("DELETE FROM roi_embedding;")
        self.db.commit()
        for collection in self._emb_collections():
            self.chroma.delete_collection(name=collection.name)
        self.chroma = setup_chromadb(self.key, self.chroma_filepath)
        self.local.collection = None
        logger.info("Chroma vector database cleared and rebuilt.")
