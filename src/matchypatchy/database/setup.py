"""
Set Up matchypatchy Database
"""
from contextlib import contextmanager
import logging
from datetime import datetime
import re
import shutil
import sqlite3
import chromadb
from chromadb.config import Settings

from matchypatchy import __version__


logger = logging.getLogger(__name__)

# Increment when the SQLite schema changes and add a matching entry to MIGRATIONS.
# Databases created before schema versioning have no schema_version column and are treated as version 1.
SCHEMA_VERSION = 5

# Tables rebuilt by a migration, {name} lets the migration create them under a temporary name.
# A relative path is only unique within its base directory: D:/2023/Site01/IMG_0001.JPG and
# D:/2024/Site01/IMG_0001.JPG are both Site01/IMG_0001.JPG
# detection_done is 1 once a file has been run through the detector, or given a full-image roi
# when no detector was selected, so later processing only runs the files that still need it
MEDIA_TABLE = '''CREATE TABLE IF NOT EXISTS {name} (
                id INTEGER PRIMARY KEY,
                base_dir_id INTEGER NOT NULL,
                relative_path TEXT NOT NULL,
                sha256 TEXT UNIQUE NOT NULL,
                ext TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                station_id INTEGER NOT NULL,
                camera_id INTEGER,
                sequence_id INTEGER,
                external_id INTEGER,
                comment TEXT,
                detection_done INTEGER NOT NULL DEFAULT 0,
                UNIQUE (base_dir_id, relative_path),
                FOREIGN KEY (base_dir_id) REFERENCES uploads (id) ON DELETE CASCADE,
                FOREIGN KEY (station_id) REFERENCES station (id) ON DELETE CASCADE,
                FOREIGN KEY (camera_id) REFERENCES camera (id) ON DELETE SET NULL,
                FOREIGN KEY (sequence_id) REFERENCES sequence (id) ON DELETE SET NULL);'''

# Station names repeat across surveys (each survey has its own "Site01"), but not within one
STATION_TABLE = '''CREATE TABLE IF NOT EXISTS {name} (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                lat REAL,
                long REAL,
                survey_id INTEGER NOT NULL,
                UNIQUE (name, survey_id),
                FOREIGN KEY (survey_id) REFERENCES survey (id) ON DELETE CASCADE);'''

ROI_TABLE = '''CREATE TABLE IF NOT EXISTS {name} (
                id INTEGER PRIMARY KEY,
                media_id INTEGER NOT NULL,
                frame INTEGER NOT NULL,
                bbox_x REAL NOT NULL,
                bbox_y REAL NOT NULL,
                bbox_w REAL NOT NULL,
                bbox_h REAL NOT NULL,
                viewpoint INTEGER,
                reviewed INTEGER NOT NULL,
                favorite INTEGER NOT NULL,
                individual_id INTEGER,
                FOREIGN KEY(media_id) REFERENCES media (id) ON DELETE CASCADE,
                FOREIGN KEY(individual_id) REFERENCES individual (id) ON DELETE SET NULL);'''

# One row per Re-ID model a roi has an embedding from (model is emb_model_key(...)), none if
# it has no embeddings. Mirrors the chroma collections so SQL can tell which rois each model
# still has to embed. Kept by MatchyPatchyDB.add_emb/delete_embs, rebuilt by sync_roi_embeddings
ROI_EMBEDDING_TABLE = '''CREATE TABLE IF NOT EXISTS roi_embedding (
                roi_id INTEGER NOT NULL,
                model TEXT NOT NULL,
                PRIMARY KEY (roi_id, model),
                FOREIGN KEY (roi_id) REFERENCES roi (id) ON DELETE CASCADE);'''

# Lookups that otherwise scan a whole table: a media's rois (DetectorThread._load_media, media
# deletes), a sequence's media (fetch_roi_media while matching) and an individual's rois
# (roi counts, individual deletes and merges). Created after the media and roi tables
INDEXES = ('''CREATE INDEX IF NOT EXISTS roi_media_id ON roi (media_id);''',
           '''CREATE INDEX IF NOT EXISTS media_sequence_id ON media (sequence_id);''',
           '''CREATE INDEX IF NOT EXISTS roi_individual_id ON roi (individual_id);''')

INDIVIDUAL_TABLE = '''CREATE TABLE IF NOT EXISTS {name} (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                sex TEXT);'''


def setup_database(key, filepath, db=None):
    """Set up SQLite database with required tables

    Args:
        key: Database key/version identifier
        filepath: Path to SQLite database file
        db: Optional existing connection (for thread-local usage)
    """
    # Use provided connection or create new one
    created_connection = db is None

    # Use provided connection or create new one
    if created_connection:
        db = sqlite3.connect(filepath)

    try:
        cursor = db.cursor()

        # add key to database
        cursor.execute(
            '''CREATE TABLE IF NOT EXISTS metadata (
                id INTEGER PRIMARY KEY,
                mp_version TEXT NOT NULL,
                key TEXT UNIQUE NOT NULL,
                schema_version INTEGER NOT NULL DEFAULT 0);''')
        cursor.execute("INSERT INTO metadata (mp_version, key, schema_version) VALUES (?, ?, ?);",
                       (__version__, key, SCHEMA_VERSION))

        # REGION
        cursor.execute(
            '''CREATE TABLE IF NOT EXISTS region (
                id INTEGER PRIMARY KEY,
                name TEXT UNIQUE NOT NULL,
                timezone TEXT);''')

        # SURVEY
        cursor.execute(
            '''CREATE TABLE IF NOT EXISTS survey (
                id INTEGER PRIMARY KEY,
                name TEXT UNIQUE NOT NULL,
                region_id INTEGER,
                year_start INTEGER,
                year_end INTEGER,
                FOREIGN KEY (region_id) REFERENCES region (id) ON DELETE SET NULL);''')

        # STATION
        cursor.execute(STATION_TABLE.format(name="station"))

        # CAMERA
        cursor.execute(
            '''CREATE TABLE IF NOT EXISTS camera (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                station_id INTEGER NOT NULL,
                FOREIGN KEY (station_id) REFERENCES station (id) ON DELETE CASCADE);''')

        # UPLOADS
        cursor.execute(
            '''CREATE TABLE IF NOT EXISTS uploads (
                id INTEGER PRIMARY KEY,
                base_dir TEXT UNIQUE NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP);''')

        # MEDIA
        cursor.execute(MEDIA_TABLE.format(name="media"))

        # ROI
        cursor.execute(ROI_TABLE.format(name="roi"))
        cursor.execute(ROI_EMBEDDING_TABLE)
        for index in INDEXES:
            cursor.execute(index)

        # INDIVIDUAL
        cursor.execute(INDIVIDUAL_TABLE.format(name="individual"))

        # SEQUENCE
        cursor.execute(
            '''CREATE TABLE IF NOT EXISTS sequence (id INTEGER PRIMARY KEY);''')

        # THUMBNAILS
        cursor.execute(
            '''CREATE TABLE IF NOT EXISTS media_thumbnails (
                id INTEGER PRIMARY KEY,
                fid INTEGER UNIQUE NOT NULL,
                filepath TEXT NOT NULL,
                FOREIGN KEY(fid) REFERENCES media (id) ON DELETE CASCADE);''')

        cursor.execute(
            '''CREATE TABLE IF NOT EXISTS roi_thumbnails (
                id INTEGER PRIMARY KEY,
                fid INTEGER UNIQUE NOT NULL,
                filepath TEXT NOT NULL,
                FOREIGN KEY(fid) REFERENCES roi (id) ON DELETE CASCADE);''')

        # Commit changes and close connection
        db.commit()

    finally:
        # Only close if we created the connection
        if created_connection:
            db.close()

    return db


def schema_signature(db):
    """Structural description of a SQLite schema (columns, foreign keys, unique constraints per table)

    Compared instead of the raw CREATE statements, which SQLite rewrites after ALTER TABLE
    """
    cursor = db.cursor()
    cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    signature = {}
    for (table,) in cursor.fetchall():
        # (name, type, notnull, default, pk)
        columns = [(c[1], c[2].upper(), c[3], c[4], c[5])
                   for c in cursor.execute(f'PRAGMA table_info("{table}")').fetchall()]
        # (referenced table, from, to, on_update, on_delete)
        foreign_keys = sorted((f[2], f[3], f[4], f[5], f[6])
                              for f in cursor.execute(f'PRAGMA foreign_key_list("{table}")').fetchall())
        uniques = []
        for index in cursor.execute(f'PRAGMA index_list("{table}")').fetchall():
            if index[2]:  # unique
                uniques.append(tuple(i[2] for i in cursor.execute(f'PRAGMA index_info("{index[1]}")').fetchall()))
        signature[table] = {"columns": columns, "foreign_keys": foreign_keys, "unique": sorted(uniques)}
    return signature


def expected_schema_signature():
    """Schema signature of a freshly created database"""
    db = sqlite3.connect(":memory:")
    try:
        setup_database("00000", None, db=db)
        return schema_signature(db)
    finally:
        db.close()


# MIGRATIONS ===================================================================
def get_schema_version(db):
    """Get schema version of an existing database, 1 if it predates schema versioning"""
    columns = [c[1] for c in db.execute("PRAGMA table_info(metadata)").fetchall()]
    if "schema_version" not in columns:
        return 1
    return db.execute("SELECT schema_version FROM metadata WHERE id=1;").fetchone()[0]


# Migration functions
def _rebuild_table(db, table, create):
    """
    Recreate a table from its current CREATE statement, keeping its rows

    SQLite cannot change a table's constraints in place. Columns the new table
    no longer has are dropped. Foreign keys must be off, or dropping the old
    table cascades to the rows that reference it.
    """
    db.execute(create.format(name=f"{table}_new"))
    new_columns = [c[1] for c in db.execute(f'PRAGMA table_info("{table}_new")').fetchall()]
    old_columns = [c[1] for c in db.execute(f'PRAGMA table_info("{table}")').fetchall()]
    columns = ", ".join(c for c in new_columns if c in old_columns)
    db.execute(f"INSERT INTO {table}_new ({columns}) SELECT {columns} FROM {table};")
    db.execute(f"DROP TABLE {table};")
    db.execute(f"ALTER TABLE {table}_new RENAME TO {table};")


@contextmanager
def _schema_change(db):
    """
    Run a migration step and its version bump as one transaction with foreign keys off

    Rebuilding a table drops the old one, which would otherwise cascade to the
    rows that reference it. Foreign keys can't be switched inside a transaction.
    """
    db.commit()
    foreign_keys = db.execute("PRAGMA foreign_keys;").fetchone()[0]
    db.execute("PRAGMA foreign_keys = OFF;")
    try:
        db.execute("BEGIN;")
        yield
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.execute(f"PRAGMA foreign_keys = {foreign_keys};")


def _migrate_1_to_2(db):
    """
    Bring a database from before schema versioning up to date

    Adds metadata.schema_version, drops the unused individual.age, makes
    media.relative_path unique within its base directory instead of across all of
    them, and adds media.detection_done
    """
    metadata_columns = [c[1] for c in db.execute("PRAGMA table_info(metadata)").fetchall()]
    if "schema_version" not in metadata_columns:
        db.execute("ALTER TABLE metadata ADD COLUMN schema_version INTEGER NOT NULL DEFAULT 0;")
    _rebuild_table(db, "individual", INDIVIDUAL_TABLE)
    _rebuild_table(db, "media", MEDIA_TABLE)
    # a roi with a box came from a detector (or the full-image fallback); media without
    # one, either no rois or only rois imported without a box, still need detection
    db.execute("""UPDATE media SET detection_done = 1
                  WHERE EXISTS (SELECT 1 FROM roi WHERE roi.media_id = media.id AND roi.bbox_w != -1);""")


def _migrate_2_to_3(db):
    """
    Make station names unique within a survey

    Older builds could add a second station with a name already used in its survey:
    every folder import without a station level added a new "Default Station", and
    the station manager didn't check names. Each set of same-named stations in a survey
    is merged into its oldest (lowest id) station before the constraint is added: media
    and cameras move to it, and it takes a duplicate's lat/long where it has none.
    Cameras that end up with the same name under that station are merged the same way,
    the importers look them up by name within a station so a repeat would be ambiguous.
    """
    duplicates = db.execute("""SELECT s.id, keep.id FROM station s
                               JOIN (SELECT MIN(id) AS id, name, survey_id FROM station
                                     GROUP BY name, survey_id HAVING COUNT(*) > 1) keep
                                 ON s.name = keep.name AND s.survey_id = keep.survey_id
                               WHERE s.id != keep.id
                               ORDER BY s.id;""").fetchall()
    for duplicate_id, keep_id in duplicates:
        db.execute("""UPDATE station SET
                          lat = COALESCE(lat, (SELECT lat FROM station WHERE id = :dup)),
                          long = COALESCE(long, (SELECT long FROM station WHERE id = :dup))
                      WHERE id = :keep;""", {"dup": duplicate_id, "keep": keep_id})
        db.execute("UPDATE media SET station_id = ? WHERE station_id = ?;", (keep_id, duplicate_id))
        db.execute("UPDATE camera SET station_id = ? WHERE station_id = ?;", (keep_id, duplicate_id))
        db.execute("DELETE FROM station WHERE id = ?;", (duplicate_id,))
    if duplicates:
        logger.info(f"Merged {len(duplicates)} station(s) that repeated a name within their survey")

    keep_station_ids = {keep_id for _, keep_id in duplicates}
    camera_duplicates = db.execute("""SELECT c.id, keep.id FROM camera c
                                      JOIN (SELECT MIN(id) AS id, name, station_id FROM camera
                                            GROUP BY name, station_id HAVING COUNT(*) > 1) keep
                                        ON c.name = keep.name AND c.station_id = keep.station_id
                                      WHERE c.id != keep.id;""").fetchall()
    for duplicate_id, keep_id in camera_duplicates:
        # only under stations that took in a duplicate, leave the rest of the cameras as they were
        station_id = db.execute("SELECT station_id FROM camera WHERE id = ?;", (keep_id,)).fetchone()[0]
        if station_id not in keep_station_ids:
            continue
        db.execute("UPDATE media SET camera_id = ? WHERE camera_id = ?;", (keep_id, duplicate_id))
        db.execute("DELETE FROM camera WHERE id = ?;", (duplicate_id,))

    _rebuild_table(db, "station", STATION_TABLE)


def _migrate_3_to_4(db):
    """
    Replace the roi.emb flag with the roi_embedding table

    roi.emb was a single 0/1, it couldn't say which Re-ID model a roi was embedded by
    or that it had embeddings from more than one. The table is filled from the chroma
    collections when the database opens (MatchyPatchyDB.sync_roi_embeddings), the
    migration can't reach them.
    """
    _rebuild_table(db, "roi", ROI_TABLE)
    db.execute(ROI_EMBEDDING_TABLE)


def _migrate_4_to_5(db):
    """
    Index roi.media_id, media.sequence_id and roi.individual_id

    Without them each lookup scans the whole table: DetectorThread._load_media scanned roi
    once per media, so loading media grew with media x rois, and matching scanned roi for
    every sequence it fetched
    """
    for index in INDEXES:
        db.execute(index)


MIGRATIONS = {1: _migrate_1_to_2, 2: _migrate_2_to_3, 3: _migrate_3_to_4, 4: _migrate_4_to_5}


def migrate_database(db, filepath):
    """Upgrade an existing database to SCHEMA_VERSION, backing up the file first

    Returns the schema version of the database after migration
    """
    version = get_schema_version(db)
    if version >= SCHEMA_VERSION:
        return version

    backup_path = filepath.with_name(f"{filepath.name}.schema{version}.bak")
    shutil.copy2(filepath, backup_path)
    logger.info(f"Migrating database schema from version {version} to {SCHEMA_VERSION}, backup saved to {backup_path}")

    while version < SCHEMA_VERSION:
        # commit each step with its version bump, so an interrupted migration resumes from the last finished step
        with _schema_change(db):
            MIGRATIONS[version](db)
            db.execute("UPDATE metadata SET schema_version=? WHERE id=1;", (version + 1,))
        version += 1
        logger.info(f"Database schema migrated to version {version}")
    return version


# Each Re-ID model gets its own chroma collection: a collection's dimension is fixed by
# its first vector, and embeddings from different models can't be compared anyway.
# The original collection holds the project key and MiewID embeddings, which were
# stored before there was a collection per model
KEY_COLLECTION = "embedding_collection"
KEY_COLLECTION_MODELS = {"MiewID_v3", "miewid_v3"}  # models.yml renamed the key
KEY_COLLECTION_MODEL = "MiewID_v3"  # current models.yml key of the key collection's model
EMB_COLLECTION_PREFIX = "emb_"


def emb_model_key(model):
    """
    Key roi.emb records for a Re-ID model's embeddings

    None (projects from before REID_KEY was saved) and the old MiewID key share the key
    collection, so they become its current key and name one model in roi_embedding.
    Called by MatchyPatchyDB wherever it reads or writes roi_embedding.model.
    """
    if model is None or model in KEY_COLLECTION_MODELS:
        return KEY_COLLECTION_MODEL
    return str(model)


def emb_collection_name(model):
    """Name of the chroma collection holding a Re-ID model's embeddings, the key collection for None"""
    if model is None or model in KEY_COLLECTION_MODELS:
        return KEY_COLLECTION
    # chroma names allow [a-zA-Z0-9._-], starting and ending alphanumeric
    slug = re.sub(r"[^A-Za-z0-9._-]", "_", str(model)).strip("._-")
    return f"{EMB_COLLECTION_PREFIX}{slug}"


def is_emb_collection(name):
    """Whether a chroma collection name holds embeddings"""
    return name == KEY_COLLECTION or name.startswith(EMB_COLLECTION_PREFIX)


def emb_collection(client, key, model):
    """Get a Re-ID model's embedding collection, creating it on first use"""
    name = emb_collection_name(model)
    try:
        return client.get_collection(name=name)
    except Exception:
        # the key collection is made with the project and never created here
        if name == KEY_COLLECTION:
            raise
    try:
        return client.create_collection(
            name=name,
            metadata={
                "description": f"Embeddings from {model}",
                "created": str(datetime.now()),
                "hnsw:space": "cosine",
                "key": key,
                "model": str(model),
            }
        )
    except Exception:
        # another thread created it first
        return client.get_collection(name=name)


def setup_chromadb(key, filepath):
    """Set up ChromaDB vector database for embeddings"""
    client = chromadb.PersistentClient(str(filepath), settings=Settings(anonymized_telemetry=False))
    client.create_collection(
        name=KEY_COLLECTION,
        metadata={
            "description": "Embedding Collection",
            "created": str(datetime.now()),
            "hnsw:space": "cosine",
            "key": key
        }
    )
    return client
