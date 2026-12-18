"""Build the offline locality index from https://download.geonames.org/export/dump/cities500.zip."""

from collections import defaultdict
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile


def build(source):
    tiles = defaultdict(list)
    with ZipFile(source) as archive, archive.open('cities500.txt') as rows:
        for line in rows:
            fields = line.decode('utf-8').split('\t')
            if fields[7] == 'PPLX':  # Prefer localities to neighbourhoods.
                continue
            lat, lon = fields[4:6]
            tile = f'{int(float(lat) // 2)}_{int(float(lon) // 2)}'
            tiles[tile].append(f'{lat}\t{lon}\t{fields[1]}\t{fields[8]}\n')
    destination = Path(__file__).resolve().parents[1] / 'app' / 'places.zip'
    with ZipFile(destination, 'w', compression=ZIP_DEFLATED) as archive:
        archive.comment = (b'GeoNames https://www.geonames.org/ cities500, coordinates, names and country codes '
                           b'grouped by tile. CC BY 4.0 https://creativecommons.org/licenses/by/4.0/')
        for tile, rows in tiles.items():
            archive.writestr(tile, ''.join(rows))


if __name__ == '__main__':
    build(sys.argv[1])
