"""Offline locality lookup. GeoNames cities500 (CC BY 4.0), https://www.geonames.org/."""

from collections import defaultdict
from functools import lru_cache
import math
from pathlib import Path
from zipfile import BadZipFile, ZipFile


@lru_cache(maxsize=1)
def _catalog():
    return ZipFile(Path(__file__).resolve().parents[1] / 'places.zip')


@lru_cache(maxsize=64)
def _tile(y, x):
    cells = defaultdict(list)
    try:
        rows = _catalog().read(f'{y}_{x}').decode('utf-8').splitlines()
    except (KeyError, OSError, BadZipFile):
        return cells
    for row in rows:
        lat, lon, name, country = row.split('\t')
        lat, lon = float(lat), float(lon)
        cells[math.floor(lat * 4), math.floor(lon * 4)].append((lat, lon, name, country))
    return cells


@lru_cache(maxsize=8192)
def nearby_place(latitude, longitude):
    if latitude is None or longitude is None or not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        return None
    # Search within 25 km. A nearby population centre is not an administrative boundary.
    radius = math.degrees(25 / 6371)
    scale = math.cos(math.radians(latitude))
    span = 180 if abs(latitude) + radius >= 90 else math.degrees(
        math.asin(math.sin(math.radians(radius)) / scale))
    best = math.sin(25 / (2 * 6371)) ** 2
    label = None
    for y in range(math.floor((latitude - radius) * 4), math.floor((latitude + radius) * 4) + 1):
        for column in range(math.floor((longitude - span) * 4), math.floor((longitude + span) * 4) + 1):
            x = (column + 720) % 1440 - 720
            for lat, lon, name, country in _tile(y // 8, x // 8).get((y, x), ()):
                distance = (math.sin(math.radians(lat - latitude) / 2) ** 2 +
                            scale * math.cos(math.radians(lat)) * math.sin(math.radians(lon - longitude) / 2) ** 2)
                if distance < best:
                    best = distance
                    label = f'Cerca de {name} ({country})'
    return label


def place_name(payload, latitude, longitude):
    return (payload or {}).get('location_name') or nearby_place(latitude, longitude)
