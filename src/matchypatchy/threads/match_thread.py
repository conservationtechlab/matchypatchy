"""
QThread for Matching Embeddings

"""
import pandas as pd
from PyQt6.QtCore import QThread, pyqtSignal
from matchypatchy.algorithm.match_object import MatchObject

# rois of consecutive sequences queried in one batch_knn call; chroma's cost per roi drops
# about 30% from 1 to 25 rois per call and levels off by 100
KNN_BATCH_ROIS = 100


class MatchEmbeddingThread(QThread):
    progress_update = pyqtSignal(int)  # Signal to update the progress bar
    ranked_queries_return = pyqtSignal(list)
    done = pyqtSignal()

    def __init__(self, mpDB, rois, sequences, k=3, metric='cosine', threshold=70,
                 filter_dict=None, valid_stations=None):
        super().__init__()
        self.mpDB = mpDB
        # drop unnecessary columns from the ROIs dataframe
        self.rois = rois.drop(['frame', 'bbox_x', 'bbox_y', 'bbox_w', 'bbox_h',
                               'comment', 'name', 'sex'], axis=1).reset_index()
        # dict of sequence_id: roi_ids
        self.sequences = sequences
        self.n = len(sequences)
        self.k = k
        self.metric = metric
        if self.metric == 'cosine':
            self.threshold = 1 - (threshold / 100)
        else:
            self.threshold = 100 - threshold
        self.filter_dict = filter_dict
        self.valid_stations = valid_stations

        # Pre-compute lookup dictionaries for fast filtering, and each roi's row to keep table order
        self.roi_id_map = self.rois.set_index('id').to_dict('index')
        self.roi_position = {rid: i for i, rid in enumerate(self.rois['id'])}
        self.sequence_id_to_rois = {s: rois_list for s, rois_list in sequences.items()}
        self.ided_sequences = set(self.rois[~self.rois["individual_id"].isna()]["sequence_id"].unique())
        
        
        self.match_object_list = []  # list of match objects
        self.ranked_sequences = []
        self.ranked_sequences_without_query_order = []

    def run(self):
        """
        # Before running, get sequences of ROIS
        # 1. Get KNN for each ROI in sequence
        # 1b. Remove duplicates for each ROI
        # 2. Filter out matches from same sequence, same individual, different viewpoint, low confidence
        # 2b. Remove duplicates for each sequence
        # 3. Rank ROIs by match scores, prioritize previously IDd individuals
        # 4. Pad sequences to include all ROIs from matched sequences
        """
        # sequences to query with their position, for progress; rois without a sequence
        # group under a null key with no ids, and IDed sequences are skipped
        todo = [(i, s) for i, s in enumerate(self.sequences)
                if self.sequences[s] and s not in self.ided_sequences]
        start = 0
        while start < len(todo) and not self.isInterruptionRequested():
            # whole sequences, up to KNN_BATCH_ROIS rois, share one batch_knn call
            batch, n_rois = [], 0
            while start < len(todo) and (not batch or n_rois + len(self.sequences[todo[start][1]]) <= KNN_BATCH_ROIS):
                batch.append(todo[start])
                n_rois += len(self.sequences[todo[start][1]])
                start += 1
            knn = self.mpDB.batch_knn([rid for _, s in batch for rid in self.sequences[s]], k=self.k)

            for i, s in batch:
                sequence_rois = self.sequences[s]
                # get all neighbors for given sequence, dict rid:distance
                all_neighbors = self.batch_roi_knn(sequence_rois, knn)
                # filter neighbors for valid matches
                filtered_neighbors = self.filter_valid(sequence_rois, all_neighbors)

                if filtered_neighbors:
                    # query rois in table order; rank_sequences adds viewpoints and the match data
                    query_data = pd.DataFrame({'id': sorted((r for r in sequence_rois if r in self.roi_id_map),
                                                            key=self.roi_position.get)})

                    # create match object to store matches and data for each sequence, to be used in ranking and padding
                    match_object = MatchObject(s, filtered_neighbors, query_data, None)
                    self.match_object_list.append(match_object)

            completed_percentage = round((100 * (batch[-1][0] + 1) / self.n) - 1)
            self.progress_update.emit(completed_percentage)

        # rank sequences if matches found
        if len(self.match_object_list) > 0:
            # rank sequences by number of matches and ided status of matches
            self.rank()

        self.progress_update.emit(100)
        self.ranked_queries_return.emit(self.match_object_list)

    # STEP 1: Batch KNN queries
    def batch_roi_knn(self, sequence_rois, knn):
        """
        Merge the KNN results of a sequence's rois into {neighbor id: nearest distance}

        knn is batch_knn's result for a batch of sequences, run() queries several
        at once; rois without an embedding have no entry.
        """
        all_neighbors = {}
        for roi_id in sequence_rois:
            if roi_id not in knn:
                continue
            neighbor_ids, distances = knn[roi_id]
            # Skip self-match (first result)
            for neighbor_id, distance in zip(neighbor_ids[1:], distances[1:]):
                if neighbor_id not in all_neighbors:
                    all_neighbors[neighbor_id] = distance
                else:
                    # Keep the minimum distance for each neighbor
                    all_neighbors[neighbor_id] = min(all_neighbors[neighbor_id], distance)

        return all_neighbors

    # STEP 2
    def filter_valid(self, sequence_rois, neighbors):
        """
        Filters neighbors by distance threshold and ensures they are not the same individual or sequence already

        A neighbor is kept if any query roi allows it: a different individual and
        sequence and the same viewpoint, each check passing when the query's is unknown.
        Rois are looked up in roi_id_map; filtering the roi table instead cost a scan
        of every roi per sequence. Returns {roi id: distance} in table order;
        neighbors without a roi (an orphaned embedding) are dropped.
        """
        queries = [self.roi_id_map[r] for r in sequence_rois if r in self.roi_id_map]
        valid = {}
        for rid in sorted((r for r in neighbors if r in self.roi_id_map), key=self.roi_position.get):
            distance = neighbors[rid]
            if not 0 < distance < self.threshold:
                continue
            roi = self.roi_id_map[rid]
            if any((pd.isna(q['individual_id']) or q['individual_id'] != roi['individual_id'])
                   and (pd.isna(q['sequence_id']) or q['sequence_id'] != roi['sequence_id'])
                   and (pd.isna(q['viewpoint']) or q['viewpoint'] == roi['viewpoint'])
                   for q in queries):
                valid[rid] = distance
        return valid

    # STEP 3: Batch ranking with single sort
    def rank(self):
        """
        Rank match objects based on multiple criteria:  IDed status, favorites, and distance
        """
        # Get the set of favorite ROIs and IDed ROIs
        favorite_rids_set = set(self.rois[self.rois["favorite"] == 1]["id"].tolist())
        ided_rids_set = set(self.rois[~self.rois["individual_id"].isna()]["id"].tolist())

    
        # Apply ranking to all matches at once
        for match_object in self.match_object_list:
            match_object.rank_sequences(self.roi_id_map, self.sequences, favorite_rids_set, ided_rids_set)
            match_object.order_matches_by_viewpoint()

        # prioritize by number of matches and ided status
        self.match_object_list = sorted(self.match_object_list, key=lambda x: len(x.neighbors), reverse=True)
        if len(ided_rids_set) > 0:
            self.match_object_list = sorted(self.match_object_list, key=lambda x: any(item[0] in ided_rids_set for item in x.neighbors), reverse=True)
