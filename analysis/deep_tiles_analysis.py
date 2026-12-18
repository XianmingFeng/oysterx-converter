#!/usr/bin/env python3
"""Independent checks for OysterX tiles high-density visit grid decoding."""

import collections
import json
import math
import os
import sqlite3
import tempfile
import zlib
from contextlib import closing
from pathlib import Path


def stream_key_to_high16(key):
    value = 0
    for index, char in enumerate(key):
        value |= (ord(char) - ord("a")) << (index * 4)
    return value


def morton_encode(x, y):
    value = 0
    for bit in range(16):
        value |= ((x >> bit) & 1) << (2 * bit)
        value |= ((y >> bit) & 1) << (2 * bit + 1)
    return value


def iter_tiles_streams(path):
    data = Path(path).read_bytes()
    offset = 0
    while offset + 10 <= len(data):
        if data[offset] != 1 or data[offset + 1] != 4:
            offset += 1
            continue
        key_bytes = data[offset + 2 : offset + 6]
        if not all(ord("a") <= byte <= ord("p") for byte in key_bytes):
            offset += 1
            continue
        compressed_len = int.from_bytes(data[offset + 6 : offset + 10], "little")
        compressed = data[offset + 10 : offset + 10 + compressed_len]
        try:
            decompressed = zlib.decompress(compressed)
        except zlib.error:
            offset += 1
            continue
        if decompressed.startswith(b"SQLite format 3\x00"):
            yield key_bytes.decode("ascii"), stream_key_to_high16(key_bytes.decode("ascii")), decompressed
            offset += 10 + compressed_len
        else:
            offset += 1


def count_bits(blob):
    return sum(bin(byte).count("1") for byte in blob or b"")


def tile_bit_set(blob, position):
    return bool(blob[position // 8] & (1 << (position % 8)))


def story_to_tile_and_bit(lat, lon):
    x = (lon + 180.0) / 360.0 * 65536.0
    sin_lat = math.sin(math.radians(lat))
    y = (0.5 - math.log((1 + sin_lat) / (1 - sin_lat)) / (4 * math.pi)) * 65536.0
    tile_x = int(math.floor(x))
    tile_y = int(math.floor(y))
    bit_x = min(63, max(0, int((x - tile_x) * 64)))
    bit_y = min(63, max(0, int((y - tile_y) * 64)))
    return morton_encode(tile_x, tile_y), bit_y * 64 + bit_x


def main():
    streams = 0
    records = 0
    bits = 0
    tile_lookup = {}
    for key, high16, decompressed in iter_tiles_streams("tiles"):
        streams += 1
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tiles.sqlite"
            path.write_bytes(decompressed)
            with closing(sqlite3.connect(path)) as conn:
                for low16, tile_data, timestamp in conn.execute("SELECT TileIdx, TileData, Timestamp FROM OXDB_Tile"):
                    combined = (high16 << 16) | low16
                    records += 1
                    bits += count_bits(tile_data)
                    tile_lookup[combined] = tile_data

    user = sqlite3.connect("OXDB_user")
    checked = exact = near = 0
    for lat, lon in user.execute("SELECT latitude, longitude FROM OXStory ORDER BY Time"):
        combined, bit_pos = story_to_tile_and_bit(lat, lon)
        blob = tile_lookup.get(combined)
        if blob is None:
            continue
        checked += 1
        if tile_bit_set(blob, bit_pos):
            exact += 1
        bit_x = bit_pos % 64
        bit_y = bit_pos // 64
        found = False
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                x = bit_x + dx
                y = bit_y + dy
                if 0 <= x < 64 and 0 <= y < 64 and tile_bit_set(blob, y * 64 + x):
                    found = True
                    break
            if found:
                break
        if found:
            near += 1
    user.close()

    result = collections.OrderedDict(
        [
            ("streams", streams),
            ("tile_records", records),
            ("visit_cells", bits),
            ("story_points_checkable", checked),
            ("story_points_exact_hits", exact),
            ("story_points_near_5x5_hits", near),
        ]
    )
    os.makedirs("analysis", exist_ok=True)
    with open("analysis/deep_tiles_analysis.json", "w", encoding="utf-8") as handle:
        json.dump(result, handle, indent=2)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
