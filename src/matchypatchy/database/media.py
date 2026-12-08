"""
Functions for Manipulating and Processing ROIs
"""
import hashlib
import os
from pathlib import Path
from dataclasses import dataclass
import pandas as pd


IMAGE_EXT = ['.jpg', '.jpeg', '.png', '.bmp', '.tif', '.tiff']
VIDEO_EXT = ['.mp4', '.avi', '.mov', '.mkv', '.wmv']

# Column names returned by fetch_roi_media (roi joined with media and individual)
COLUMNS = [
    'id', 'frame', 'bbox_x', 'bbox_y', 'bbox_w', 'bbox_h', 'viewpoint',
    'reviewed', 'favorite', 'media_id', 'individual_id', 'emb',
    'filepath', 'sha256', 'ext', 'timestamp', 'station_id', 'camera_id',
    'sequence_id', 'external_id', 'comment', 'name', 'sex', ]


@dataclass
class EditObject:
    """Class to represent an edit made to a media/ROI"""
    rid: int
    mid: int
    reference: str
    previous_value: any
    new_value: any


def get_sha256(path: str | Path,
               chunk_size: int = 1024 * 1024) -> str:
    """
    Calculate the SHA256 hash of a file in chunks and return the hexadecimal to avoid adding duplicate files
    """
    if not Path(path).exists():
        return None
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while chunk := f.read(chunk_size):
            h.update(chunk)
    return h.hexdigest()



def filepath_sql(base_dir, relative_path):
    """
    SQL expression joining an upload's base_dir and a media relative_path into a full path.

    Used by every query that selects a media filepath (mpdb, fetch_media, fetch_roi,
    reid_thread). base_dir and relative_path keep the separators of the OS that imported
    them, so a project imported on Windows has "H:\\Images" and "7\\a.jpg"; the other
    OS's separator is swapped for os.sep in both so the whole path uses the current OS's
    separator. Kept as one function so all those queries build the same path.
    """
    other = '/' if os.sep == '\\' else '\\'
    return (f"REPLACE({base_dir}, '{other}', '{os.sep}') || '{os.sep}' || "
            f"REPLACE({relative_path}, '{other}', '{os.sep}')")


def emb_sql(roi_id):
    """
    SQL expression that is 1 if the roi has an embedding from the active Re-ID model, else 0

    Binds one ? to mpDB.emb_model, so it goes first in the query's params. Used by every
    query that returns the emb column (mpdb.all_media, fetch_roi) and rois_without_embeddings,
    so the rois matching can use and the ones Process still has to embed agree.
    """
    return f"EXISTS (SELECT 1 FROM roi_embedding e WHERE e.roi_id = {roi_id} AND e.model = ?)"


def native_relative_path(relative_path):
    """
    relative_path with the current OS's separators, the Python twin of filepath_sql.

    Used by VerifyNewBaseDirsThread, which joins relative paths onto a new base
    directory in Python rather than SQL.
    """
    other = '/' if os.sep == '\\' else '\\'
    return str(relative_path).replace(other, os.sep)


def fetch_media(mpDB, ids=None, counts=False, quiet=True):
    """
    Fetches all media info with full paths, converts to dataframe
    """
    # select ids, an empty list selects nothing (not everything)
    if ids is not None:
        ids = [int(i) for i in ids]
        row_cond = f"WHERE m.id IN ({', '.join('?' * len(ids))})"
        params = ids
    else:
        row_cond = None
        params = ()

    # fetch counts for media table data_type=0
    if counts:
        query = f"""
            SELECT
                m.id, m.base_dir_id, m.relative_path, m.sha256, m.ext,
                m.timestamp, m.station_id, m.camera_id, m.sequence_id,
                m.external_id, m.comment,
                COUNT(roi.id) AS roi_count,
                {filepath_sql('u.base_dir', 'm.relative_path')} AS filepath
            FROM media m
            LEFT JOIN uploads u ON m.base_dir_id = u.id
            LEFT JOIN roi ON roi.media_id = m.id
            {row_cond if row_cond else ''}
            GROUP BY m.id
        """

        columns = ["id", "base_dir_id", "relative_path", "sha256", "ext",
                   "timestamp", 'station_id', "camera_id", 'sequence_id',
                   "external_id", 'comment', 'roi_count', 'filepath']

        media = mpDB.query(query, params, quiet=quiet)

    # Query media with joined full paths no counts
    else:
        query = f"""
            SELECT
                m.id, m.base_dir_id, m.relative_path, m.sha256, m.ext,
                m.timestamp, m.station_id, m.camera_id, m.sequence_id,
                m.external_id, m.comment,
                {filepath_sql('u.base_dir', 'm.relative_path')} AS filepath
            FROM media m
            LEFT JOIN uploads u ON m.base_dir_id = u.id
            {row_cond if row_cond else ''}
        """

        columns = ["id", "base_dir_id", "relative_path", "sha256", "ext",
                   "timestamp", 'station_id', "camera_id", 'sequence_id',
                   "external_id", 'comment', 'filepath']

        media = mpDB.query(query, params, quiet=quiet)

    # convert to dataframe and return
    if media:
        media = pd.DataFrame(media, columns=columns)
        media = media.replace({float('nan'): None})
        return media
    # return empty dataframe if no media found
    return pd.DataFrame()


def fetch_roi(mpDB, media_id=None, quiet=True):
    """
    Fetches roi table with media filepaths, converts to dataframe
    """
    query = f"""
        SELECT
            r.id, r.media_id, r.frame, r.bbox_x, r.bbox_y, r.bbox_w, r.bbox_h,
            r.viewpoint, r.reviewed, r.favorite, r.individual_id, {emb_sql('r.id')} AS emb,
            {filepath_sql('u.base_dir', 'm.relative_path')} AS filepath
        FROM roi r
        JOIN media m ON r.media_id = m.id
        LEFT JOIN uploads u ON m.base_dir_id = u.id
    """

    params = [mpDB.emb_model]
    if media_id:
        query += " WHERE r.media_id = ?"
        params.append(int(media_id))

    manifest = mpDB.query(query, params, quiet=quiet)

    if manifest:
        rois = pd.DataFrame(manifest, columns=["roi_id", "media_id", "frame", "bbox_x", "bbox_y", "bbox_w", "bbox_h",
                                               "viewpoint", "reviewed", "favorite", "individual_id", "emb", "filepath"])
        rois['viewpoint'] = pd.to_numeric(rois['viewpoint'], errors='coerce').astype('Int64')
        rois = rois.replace({float('nan'): None})
        return rois

    # return empty dataframe if no roi found
    return pd.DataFrame()


def fetch_roi_media(mpDB, rids=None, sequence_ids=None, reset_index=True):
    """
    Fetch Combined Roi and Media Info for Media Table
    columns = ['id', 'frame', 'bbox_x', 'bbox_y', 'bbox_w', 'bbox_h', 'viewpoint',
                'reviewed', 'favorite', 'media_id', 'individual_id', 'emb',
                'filepath', 'sha256', 'ext', 'timestamp', 'station_id', 'camera_id', 'sequence_id', 'external_id',
                'comment', 'name', 'sex']
    """
    # an empty list selects nothing (not everything)
    if rids is not None:
        ids_str = ', '.join(map(str, rids))
        media, column_names = mpDB.all_media(row_cond=f"roi.id IN ({ids_str})")
    elif sequence_ids is not None:
        sequence_ids_str = ', '.join(map(str, sequence_ids))
        media, column_names = mpDB.all_media(row_cond=f"media.sequence_id IN ({sequence_ids_str})")
    else:
        media, column_names = mpDB.all_media()
    rois = pd.DataFrame(media, columns=column_names)
    rois['viewpoint'] = pd.to_numeric(rois['viewpoint'], errors='coerce').astype('Int64')
    rois = rois.replace({float('nan'): None})

    if reset_index:
        rois = rois.set_index("id")
    return rois


def fetch_individual(mpDB):
    """Fetches Individual Table, Converts to DataFrame"""
    individual = mpDB.select("individual")
    if individual:
        return pd.DataFrame(individual, columns=["id", "name", "sex"]).set_index("id")
    # return empty dataframe if no individual found
    return pd.DataFrame(columns=["id", "name", "sex"]).set_index("id")


def get_roi_bbox(roi):
    """Return the bbox coordinates for a given roi row"""
    columns = ["bbox_x", "bbox_y", "bbox_w", "bbox_h"]

    if set(columns).issubset(roi.columns) and roi[columns].notnull().all(axis=None):
        return roi[columns]
    # return None if bbox coordinates are not available
    return None


def get_sequence(rid, roi_media):
    """
    Return two lists of roi.ids

    Group by capture, order by frame number
    """
    sequence_id = roi_media.loc[rid, "sequence_id"]
    sequence = roi_media[roi_media['sequence_id'] == sequence_id]
    sequence = sequence.sort_values(by=['timestamp'])
    return sequence.index.to_list()


def _group_roi_ids(roi_media, column):
    """
    Map each value of column to the list of roi.ids (index) with that value

    Keys keep first-appearance order. Null values map to an empty list.
    Uses one groupby instead of filtering the whole frame once per row.
    """
    groups = roi_media.groupby(column, sort=False).indices
    ids = roi_media.index
    roi_dict = {}
    for key in dict.fromkeys(roi_media[column].to_list()):
        positions = groups.get(key)
        roi_dict[key] = ids[positions].to_list() if positions is not None else []
    return roi_dict


def _capture_order(roi_media):
    """
    Sort rois by capture: timestamp, then filepath and frame for bursts/video
    sharing a timestamp, then roi id.

    Called by sequence_roi_dict. Timestamps are parsed because they
    are stored as text in mixed formats (see sequence_thread).
    """
    if roi_media.empty:
        return roi_media
    keys = pd.DataFrame({
        'timestamp': pd.to_datetime(roi_media['timestamp'], format='mixed', errors='coerce'),
        'filepath': roi_media['filepath'],
        'frame': roi_media['frame'],
        'roi_id': roi_media.index,
    }, index=roi_media.index)
    order = keys.sort_values(['timestamp', 'filepath', 'frame', 'roi_id'],
                             kind='stable', na_position='last').index
    return roi_media.loc[order]


def sequence_roi_dict(roi_media):
    """Return dict of sequence_id: [roi.ids]"""
    return _group_roi_ids(_capture_order(roi_media), "sequence_id")


def individual_roi_dict(roi_media):
    """Return dict of individual_id: [roi.ids]"""
    return _group_roi_ids(roi_media, "individual_id")


def media_count(mpDB, survey_id):
    """
    Get number of media files associated with a given survey_id
    """
    media = mpDB.query("""SELECT media.id FROM media
                         JOIN station ON station.id = media.station_id
                         WHERE station.survey_id=?;""", (survey_id,)) or []
    return media, len(media)


# EDITS AND DELETES ============================================================
def _in_ids(ids):
    """ids as ints, with the placeholders for an IN (...) of them"""
    ids = [int(i) for i in ids]
    return ids, ", ".join("?" * len(ids))


def delete_rois(mpDB, roi_ids):
    """Delete rois with their thumbnails and embeddings, False if it failed"""
    roi_ids, placeholders = _in_ids(roi_ids)
    if not roi_ids:
        return True
    return mpDB.delete("roi", f"id IN ({placeholders})", roi_ids)


def delete_media(mpDB, media_ids):
    """Delete media with their rois, thumbnails and embeddings, False if it failed"""
    media_ids, placeholders = _in_ids(media_ids)
    if not media_ids:
        return True
    return mpDB.delete("media", f"id IN ({placeholders})", media_ids)


def update_roi_box(mpDB, roi_id, frame, bbox_x, bbox_y, bbox_w, bbox_h):
    """
    Move a roi's box, keeping its id, individual, viewpoint and favorite

    Its embeddings no longer match the box, so every model's is dropped,
    which the next Process run picks up. False if the box couldn't be saved.
    """
    saved = mpDB.edit_row("roi", roi_id, {"frame": frame,
                                          "bbox_x": round(bbox_x, 4), "bbox_y": round(bbox_y, 4),
                                          "bbox_w": round(bbox_w, 4), "bbox_h": round(bbox_h, 4)})
    if saved:
        mpDB.delete_emb(roi_id)
    return saved


def set_favorite(mpDB, roi_id, favorite):
    """Mark a roi as a favorite (1) or not (0), False if it couldn't be saved"""
    return mpDB.edit_row("roi", roi_id, {"favorite": int(favorite)})


def clear_project_data(mpDB):
    """
    Delete every media, roi, sequence and individual, their thumbnails and all embeddings

    Regions, surveys, stations and uploads are kept. False if any table couldn't be cleared.
    """
    cleared = all([mpDB.clear(table) for table in
                   ("media", "media_thumbnails", "roi", "roi_thumbnails", "sequence", "individual")])
    mpDB.clear_emb()
    return cleared


# media columns, the rest of an EditObject's references are roi columns or sex
MEDIA_COLUMNS = {'station_id', 'sequence_id', 'external_id', 'comment'}


def save_edits(mpDB, edits, individual_of, media_only=False):
    """
    Save EditObjects in the order they were made, return the ones that failed

    individual_of(rid) gives a roi's individual from before these edits. A sex
    edit changes the individual of its roi, using an individual_id edit earlier
    in the same save when there is one. media_only (the media view) saves
    every edit to the media, by mid.

    The edits are written as one batch_edit per table, a later edit of the same
    field winning as it would one by one: committing each edit took over five
    minutes for 20k edits. A table whose batch fails is written row by row, so
    only the edits that can't be saved are returned.
    """
    # individual_id edits applied so far, so a later sex edit targets the new individual
    assigned_iids = {}
    # table -> {row id: {column: value}}, and the edits behind each row
    updates, edits_of = {}, {}
    for edit in edits:
        target = _save_edit(edit, individual_of, assigned_iids, media_only)
        if target is not None:
            table, row_id, replace = target
            updates.setdefault(table, {}).setdefault(row_id, {}).update(replace)
            edits_of.setdefault(table, {}).setdefault(row_id, []).append(edit)

    failed = set()
    for table, rows in updates.items():
        if mpDB.batch_edit(table, rows, allow_none=True):
            continue
        for row_id, replace in rows.items():
            if not mpDB.edit_row(table, row_id, replace, allow_none=True):
                failed.update(id(edit) for edit in edits_of[table][row_id])
    # in the order they were made
    return [edit for edit in edits if id(edit) in failed]


def _save_edit(edit, individual_of, assigned_iids, media_only):
    """
    The (table, row id, {column: value}) one EditObject writes, None if it has nothing to write

    Called only by save_edits, which keeps assigned_iids across the edits of one
    save and writes the results as one batch per table.
    """
    replace_dict = {edit.reference: edit.new_value}
    if media_only or edit.reference in MEDIA_COLUMNS:
        return "media", int(edit.mid), replace_dict
    # rows without a roi id (eg. the full video row) have nothing to update
    if edit.rid is None or pd.isna(edit.rid):
        return None
    rid = int(edit.rid)
    if edit.reference == 'sex':
        iid = assigned_iids[rid] if rid in assigned_iids else individual_of(rid)
        if iid is None or pd.isna(iid):
            return None  # no individual to update
        return "individual", int(iid), replace_dict
    # naming a roi reviews it, Unknown unreviews it, same as assign_individual/clear_individual
    if edit.reference == 'individual_id':
        replace_dict['reviewed'] = 0 if edit.new_value is None or pd.isna(edit.new_value) else 1
        assigned_iids[rid] = edit.new_value
    # roi columns; individual_id and viewpoint may be cleared (Unknown / None)
    return "roi", rid, replace_dict


# MATCHING =====================================================================
def assign_individual(mpDB, roi_ids, individual_id):
    """Give rois an individual and mark them reviewed, False if it couldn't be saved"""
    updates = {int(r): {"individual_id": individual_id, "reviewed": 1} for r in roi_ids}
    return mpDB.batch_edit("roi", updates, quiet=True)


def clear_individual(mpDB, roi_ids):
    """Remove the individual from rois and mark them unreviewed, False if it couldn't be saved"""
    updates = {int(r): {"individual_id": None, "reviewed": 0} for r in roi_ids}
    return mpDB.batch_edit("roi", updates, allow_none=True, quiet=True)


# LOOKUPS ======================================================================
def media_without_rois(mpDB):
    """
    Ids of media that have no rois, or a roi without a box (bbox_w -1)

    A box drawn on such media in the edit popup fills its box-less roi (boxless_roi),
    so media leave this list once all of their rois have boxes
    """
    rows = mpDB.query("""SELECT DISTINCT media.id FROM media
                         LEFT JOIN roi ON roi.media_id = media.id
                         WHERE roi.media_id IS NULL
                         OR roi.bbox_w = -1;""")
    return [row[0] for row in rows or []]


def boxless_roi(mpDB, media_id):
    """Id of a roi of media_id without a box (bbox_w -1), the lowest if several, else None"""
    rows = mpDB.query("SELECT MIN(id) FROM roi WHERE media_id = ? AND bbox_w = -1;", (int(media_id),))
    return rows[0][0] if rows else None


def uploads_with_media_counts(mpDB):
    """(id, base_dir, created_at, number of media) of every upload directory"""
    return mpDB.query("""SELECT uploads.id, uploads.base_dir, uploads.created_at, COUNT(media.id)
                         FROM uploads LEFT JOIN media ON media.base_dir_id = uploads.id
                         GROUP BY uploads.id;""") or []

def rois_without_embeddings(mpDB):
    """Ids of rois that have no embedding from the active Re-ID model (mpDB.emb_model)"""
    rows = mpDB.query(f"""SELECT roi.id FROM roi
                          WHERE NOT {emb_sql('roi.id')};""", (mpDB.emb_model,))
    return [row[0] for row in rows or []]