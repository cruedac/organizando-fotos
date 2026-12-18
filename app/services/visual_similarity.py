"""Hamming-distance candidate search and pairwise-safe image grouping."""
from __future__ import annotations

import os

from sqlalchemy import and_, or_

from app.models.multimedia import MultimediaFile
from app.services.visual_hashing import hamming_distance


class BKTree:
    """BK-tree supporting radius searches over 64-bit perceptual hashes."""

    def __init__(self):
        self.root = None

    def add(self, value: str, item):
        numeric = int(value, 16)
        if self.root is None:
            self.root = [numeric, [item], {}]
            return

        node = self.root
        while True:
            distance = (numeric ^ node[0]).bit_count()
            if distance == 0:
                node[1].append(item)
                return
            child = node[2].get(distance)
            if child is None:
                node[2][distance] = [numeric, [item], {}]
                return
            node = child

    def search(self, value: str, radius: int) -> list:
        if self.root is None:
            return []
        numeric = int(value, 16)
        matches = []
        pending = [self.root]
        while pending:
            node = pending.pop()
            distance = (numeric ^ node[0]).bit_count()
            if distance <= radius:
                matches.extend((item, distance) for item in node[1])
            lower = distance - radius
            upper = distance + radius
            pending.extend(
                child
                for edge_distance, child in node[2].items()
                if lower <= edge_distance <= upper
            )
        return matches


def _level_for_distances(phash_distance: int, dhash_distance: int, thresholds: dict):
    for level in ('very_high', 'high', 'moderate'):
        values = thresholds[level]
        if (
            phash_distance <= values['phash']
            and dhash_distance <= values['dhash']
        ):
            return level
    return None


def _root(cluster_map: dict, node: int) -> int:
    while cluster_map[node] != node:
        cluster_map[node] = cluster_map[cluster_map[node]]
        node = cluster_map[node]
    return node


def build_similar_groups(
    thresholds: dict,
    level: str = 'moderate',
    limit: int = 100,
    algorithm_version: int = 1,
    root_path: str | None = None,
    allowed_directories: list[str] | None = None,
) -> list:
    """Build groups only when every pair of distinct fingerprints is similar."""
    if level not in ('very_high', 'high', 'moderate'):
        raise ValueError('Nivel de similitud no válido.')
    if limit < 1 or limit > 500:
        raise ValueError('limit debe estar entre 1 y 500.')

    try:
        requested = thresholds[level]
        max_phash = int(requested['phash'])
        max_dhash = int(requested['dhash'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('La configuración de umbrales visuales no es válida.') from exc
    if not (0 <= max_phash <= 64 and 0 <= max_dhash <= 64):
        raise ValueError('Los umbrales deben estar entre 0 y 64 bits.')

    query = MultimediaFile.query.filter_by(
        status='indexed',
        visual_status='indexed',
        visual_algorithm_version=algorithm_version,
    ).filter(
        MultimediaFile.visual_phash.isnot(None),
        MultimediaFile.visual_dhash.isnot(None),
        MultimediaFile.visual_algorithm_version.isnot(None),
    )
    if allowed_directories is not None:
        query = query.filter(
            MultimediaFile.folder_path.in_(allowed_directories)
        )
    elif root_path is not None:
        prefix = root_path.rstrip(os.sep) + os.sep
        query = query.filter(or_(
            MultimediaFile.folder_path == root_path,
            and_(
                MultimediaFile.folder_path >= prefix,
                MultimediaFile.folder_path < prefix + '\uffff',
            ),
        ))
    records = query.order_by(MultimediaFile.id).all()

    fingerprints = {}
    for record in records:
        key = (record.visual_phash, record.visual_dhash)
        fingerprints.setdefault(key, []).append(record)
    nodes = list(fingerprints.items())
    if not nodes:
        return []

    tree = BKTree()
    for node_id, ((phash, _), _) in enumerate(nodes):
        tree.add(phash, node_id)

    pairs = {}
    edges = []
    for left_id, ((left_phash, left_dhash), _) in enumerate(nodes):
        for right_id, phash_distance in tree.search(left_phash, max_phash):
            if right_id <= left_id:
                continue
            right_dhash = nodes[right_id][0][1]
            dhash_distance = hamming_distance(left_dhash, right_dhash)
            if dhash_distance > max_dhash:
                continue
            pair = (left_id, right_id)
            pairs[pair] = (phash_distance, dhash_distance)
            edges.append((
                max(phash_distance, dhash_distance),
                phash_distance + dhash_distance,
                pair,
            ))

    cluster_map = list(range(len(nodes)))
    clusters = {node: {node} for node in range(len(nodes))}
    for _, _, (left_id, right_id) in sorted(edges):
        left_root = _root(cluster_map, left_id)
        right_root = _root(cluster_map, right_id)
        if left_root == right_root:
            continue
        left_nodes = clusters[left_root]
        right_nodes = clusters[right_root]
        if any(
            (min(first, second), max(first, second)) not in pairs
            for first in left_nodes
            for second in right_nodes
        ):
            continue
        keep, remove = sorted((left_root, right_root))
        cluster_map[remove] = keep
        clusters[keep] = left_nodes | right_nodes
        del clusters[remove]

    results = []
    for node_ids in clusters.values():
        members = [
            record
            for node_id in node_ids
            for record in nodes[node_id][1]
        ]
        if len(members) < 2:
            continue
        distances = [
            pairs[(min(first, second), max(first, second))]
            for first in node_ids
            for second in node_ids
            if first < second
        ]
        levels = [
            _level_for_distances(phash_distance, dhash_distance, thresholds)
            for phash_distance, dhash_distance in distances
        ]
        weakest = max(
            levels,
            key=lambda item: ('very_high', 'high', 'moderate').index(item)
        ) if levels else 'very_high'
        all_fingerprints_equal = len(node_ids) == 1
        results.append({
            'kind': 'visual_duplicate' if all_fingerprints_equal else 'similar',
            'level': weakest,
            'max_phash_distance': max(
                (distance[0] for distance in distances),
                default=0,
            ),
            'max_dhash_distance': max(
                (distance[1] for distance in distances),
                default=0,
            ),
            'file_count': len(members),
            'files': [{
                'id': record.id,
                'filename': record.filename,
            } for record in sorted(members, key=lambda item: (item.filename.casefold(), item.id))],
        })

    results.sort(key=lambda group: (
        ('very_high', 'high', 'moderate').index(group['level']),
        group['files'][0]['filename'].casefold(),
        group['files'][0]['id'],
    ))
    return results[:limit]


def get_visual_file(file_id: int) -> dict | None:
    record = MultimediaFile.query.filter_by(id=file_id, status='indexed').first()
    if record is None:
        return None
    return {
        'id': record.id,
        'filename': record.filename,
        'visual_status': record.visual_status,
        'phash': record.visual_phash,
        'dhash': record.visual_dhash,
        'algorithm_version': record.visual_algorithm_version,
        'analyzed_at': (
            record.visual_analyzed_at.isoformat()
            if record.visual_analyzed_at
            else None
        ),
        'error': record.visual_error,
    }
