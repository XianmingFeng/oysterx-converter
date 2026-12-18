#!/usr/bin/env python3
"""Convert an OysterX backup workspace to GPX 1.1 and preservation XML."""

import argparse
import datetime as dt
import hashlib
import json
import mimetypes
import os
import shutil
import sqlite3
import sys
import tempfile
import zipfile
import zlib
from collections import OrderedDict
from contextlib import closing, contextmanager
from pathlib import Path
from xml.dom import minidom
from xml.sax.saxutils import escape, quoteattr
import xml.etree.ElementTree as ET


GPX_NS = "http://www.topografix.com/GPX/1/1"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
OX_NS = "https://oysterx.app/export"

USER_DB_TABLES = [
    "OXCity",
    "OXCityTable",
    "OXDBLog",
    "OXDBSetting",
    "OXLandmark",
    "OXLive",
    "OXPhoto",
    "OXProfile",
    "OXStory",
    "OXTimeLinePoint",
    "OXTrip",
    "OXTripNode",
]

WORLD_DB_TABLES = [
    "OXDBLog",
    "OXDBSetting",
    "OXDB_TileGeo",
    "OXDB_Tile_Z10",
    "OXDB_Tile_Z4",
]

MEDIA_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".heic",
    ".heif",
    ".webp",
    ".mp4",
    ".mov",
    ".m4v",
    ".aac",
    ".m4a",
}

DEFAULT_VISIT_GRID_POINTS_PER_FILE = 50000
VISIT_GRID_GPX_MODES = {"single", "split", "both"}
DEFAULT_STORY_POINTS_PER_FILE = 50000
DEFAULT_STORY_SPLIT_MAX_GAP_SECONDS = 6 * 3600
DEFAULT_STORY_SPLIT_MAX_DISTANCE_METERS = 50000.0
FOG_OF_WORLD_TRACK_MODES = {"tile-segments", "cell-segments"}


ET.register_namespace("", GPX_NS)
ET.register_namespace("xsi", XSI_NS)
ET.register_namespace("ox", OX_NS)


def utc_iso(unix_seconds):
    if unix_seconds is None:
        return None
    return dt.datetime.fromtimestamp(int(unix_seconds), tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_display(unix_seconds):
    if unix_seconds is None:
        return ""
    return dt.datetime.fromtimestamp(int(unix_seconds), tz=dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def safe_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sqlite_readonly_connect(path):
    uri = "file:{}?mode=ro".format(os.path.abspath(path))
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def table_exists(conn, table_name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone()
    return row is not None


def table_columns(conn, table_name):
    return [row["name"] for row in conn.execute("PRAGMA table_info({})".format(quote_identifier(table_name)))]


def quote_identifier(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def fetch_all(conn, table_name, order_by=None):
    if not table_exists(conn, table_name):
        return []
    sql = "SELECT * FROM {}".format(quote_identifier(table_name))
    if order_by:
        sql += " ORDER BY {}".format(order_by)
    return [dict(row) for row in conn.execute(sql)]


def fetch_table_count(conn, table_name):
    if not table_exists(conn, table_name):
        return 0
    return conn.execute("SELECT count(*) AS n FROM {}".format(quote_identifier(table_name))).fetchone()["n"]


def fetch_schema(conn):
    rows = conn.execute(
        "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
    ).fetchall()
    return [dict(row) for row in rows]


def detect_source_files(source_dir):
    files = OrderedDict()
    for name in ["OXDB_user", "OXDB_world", "memory", "tiles"]:
        path = os.path.join(source_dir, name)
        if not os.path.exists(path):
            continue
        info = OrderedDict()
        info["name"] = name
        info["path"] = os.path.abspath(path)
        info["size_bytes"] = os.path.getsize(path)
        info["sha256"] = sha256_file(path)
        info["kind"] = detect_file_kind(path, name)
        files[name] = info
    return files


def detect_file_kind(path, name):
    with open(path, "rb") as handle:
        head = handle.read(64)
    if head.startswith(b"SQLite format 3\x00"):
        return "SQLite 3 database"
    if head.startswith(b"PK\x03\x04"):
        return "Zip archive"
    if name == "tiles" and head.startswith(b"\x01\x04aadnxQ"):
        return "TTComp-like compressed tile/cache data"
    mime = mimetypes.guess_type(path)[0]
    return mime or "binary data"


def stream_key_to_high16(key):
    if len(key) != 4:
        raise ValueError("Unexpected tile stream key length: {}".format(key))
    value = 0
    for index, char in enumerate(key):
        nibble = ord(char) - ord("a")
        if nibble < 0 or nibble > 15:
            raise ValueError("Unexpected tile stream key character: {}".format(char))
        value |= nibble << (index * 4)
    return value


def morton_decode_16(value):
    x = 0
    y = 0
    for bit in range(16):
        x |= ((value >> (2 * bit)) & 1) << bit
        y |= ((value >> (2 * bit + 1)) & 1) << bit
    return x, y


def mercator_y_to_latitude(y):
    n = 3.141592653589793 - (2.0 * 3.141592653589793 * y / 65536.0)
    return rad_to_deg(atan_sinh(n))


def atan_sinh(value):
    import math

    return math.atan(math.sinh(value))


def rad_to_deg(value):
    return value * 180.0 / 3.141592653589793


def visit_cell_center_lat_lon(tile_x, tile_y, bit_pos, subgrid_size=64):
    cell_x = bit_pos % subgrid_size
    cell_y = bit_pos // subgrid_size
    x = tile_x + (cell_x + 0.5) / subgrid_size
    y = tile_y + (cell_y + 0.5) / subgrid_size
    lon = x / 65536.0 * 360.0 - 180.0
    lat = mercator_y_to_latitude(y)
    return lat, lon


def iter_set_bits_lsb(data):
    for byte_index, byte_value in enumerate(data or b""):
        if not byte_value:
            continue
        for bit in range(8):
            if byte_value & (1 << bit):
                yield byte_index * 8 + bit


def iter_tiles_streams(source_dir, analysis_dir=None):
    tiles_path = os.path.join(source_dir, "tiles")
    if not os.path.exists(tiles_path):
        return
    with open(tiles_path, "rb") as handle:
        data = handle.read()
    offset = 0
    stream_index = 0
    while offset < len(data):
        if offset + 10 > len(data):
            break
        if data[offset] != 1 or data[offset + 1] != 4:
            offset += 1
            continue
        key_bytes = data[offset + 2 : offset + 6]
        if not all(ord("a") <= byte <= ord("p") for byte in key_bytes):
            offset += 1
            continue
        compressed_len = int.from_bytes(data[offset + 6 : offset + 10], "little")
        zlib_offset = offset + 10
        compressed = data[zlib_offset : zlib_offset + compressed_len]
        if len(compressed) != compressed_len:
            break
        try:
            decompressed = zlib.decompress(compressed)
        except zlib.error:
            offset += 1
            continue
        if not decompressed.startswith(b"SQLite format 3\x00"):
            offset += 10 + compressed_len
            continue
        key = key_bytes.decode("ascii")
        high16 = stream_key_to_high16(key)
        extracted_path = None
        if analysis_dir:
            stream_dir = os.path.join(analysis_dir, "tiles_streams")
            os.makedirs(stream_dir, exist_ok=True)
            extracted_path = os.path.join(stream_dir, "stream_{:03d}_{}_{}.sqlite".format(stream_index, offset, key))
            with open(extracted_path, "wb") as handle:
                handle.write(decompressed)
        yield OrderedDict(
            [
                ("stream_index", stream_index),
                ("source_offset", offset),
                ("zlib_offset", zlib_offset),
                ("compressed_len", compressed_len),
                ("key", key),
                ("high16", high16),
                ("decompressed_bytes", decompressed),
                ("extracted_path", extracted_path),
            ]
        )
        stream_index += 1
        offset += 10 + compressed_len


def collect_zip_entries(zip_path):
    entries = []
    if not os.path.exists(zip_path):
        return entries
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            entries.append(
                OrderedDict(
                    [
                        ("path", info.filename),
                        ("size_bytes", info.file_size),
                        ("compressed_size_bytes", info.compress_size),
                        ("is_dir", info.is_dir()),
                        ("modified", "%04d-%02d-%02dT%02d:%02d:%02d" % info.date_time),
                    ]
                )
            )
    return entries


def extract_memory_media(source_dir, output_dir):
    zip_path = os.path.join(source_dir, "memory")
    entries = collect_zip_entries(zip_path)
    extracted = []
    if not entries:
        return extracted
    media_dir = os.path.join(output_dir, "extracted_media")
    os.makedirs(media_dir, exist_ok=True)
    with zipfile.ZipFile(zip_path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            ext = os.path.splitext(info.filename)[1].lower()
            if ext not in MEDIA_EXTENSIONS:
                continue
            target = safe_join(media_dir, info.filename)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with archive.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(
                OrderedDict(
                    [
                        ("archive_path", info.filename),
                        ("output_path", os.path.abspath(target)),
                        ("size_bytes", info.file_size),
                        ("sha256", sha256_file(target)),
                    ]
                )
            )
    return extracted


def safe_join(base_dir, archive_path):
    target = os.path.abspath(os.path.join(base_dir, archive_path))
    base_abs = os.path.abspath(base_dir)
    if target != base_abs and not target.startswith(base_abs + os.sep):
        raise ValueError("Unsafe archive path: {}".format(archive_path))
    return target


def build_city_index(city_rows):
    index = {}
    for row in city_rows:
        city_idx = row.get("CityIdx")
        if city_idx is None:
            continue
        index.setdefault(city_idx, row)
    return index


def city_label(city):
    if not city:
        return None
    parts = []
    province = city.get("Province")
    if province:
        parts.append(str(province))
    country_idx = city.get("CountryIdx")
    if country_idx is not None:
        parts.append("CountryIdx {}".format(country_idx))
    if not parts:
        return "CityIdx {}".format(city.get("CityIdx"))
    return ", ".join(parts)


def add_text(parent, tag, text, namespace=None, attrib=None):
    if namespace:
        elem = ET.SubElement(parent, "{{{}}}{}".format(namespace, tag), attrib or {})
    else:
        elem = ET.SubElement(parent, tag, attrib or {})
    elem.text = safe_text(text)
    return elem


def add_raw_row(parent, row_name, row):
    elem = ET.SubElement(parent, row_name)
    for key, value in row.items():
        field = ET.SubElement(elem, "field", {"name": str(key)})
        if value is None:
            field.set("null", "true")
        elif isinstance(value, bytes):
            field.set("encoding", "hex")
            field.text = value.hex()
        else:
            field.text = str(value)
    return elem


def generate_gpx(story_rows, timeline_rows, city_index, output_path):
    root = ET.Element(
        "{{{}}}gpx".format(GPX_NS),
        {
            "version": "1.1",
            "creator": "convert_oysterx.py",
            "{{{}}}schemaLocation".format(XSI_NS): (
                "http://www.topografix.com/GPX/1/1 "
                "http://www.topografix.com/GPX/1/1/gpx.xsd"
            ),
        },
    )
    metadata = ET.SubElement(root, "{{{}}}metadata".format(GPX_NS))
    add_text(metadata, "{{{}}}name".format(GPX_NS), "OysterX timeline export")
    add_text(metadata, "{{{}}}desc".format(GPX_NS), "Converted from OysterX backup OXDB_user.OXStory")
    add_text(metadata, "{{{}}}time".format(GPX_NS), utc_iso(int(dt.datetime.now(tz=dt.timezone.utc).timestamp())))

    story_by_time = {row.get("Time"): row for row in story_rows}
    for row in timeline_rows:
        story = story_by_time.get(row.get("Time"))
        if not story:
            continue
        wpt = ET.SubElement(
            root,
            "{{{}}}wpt".format(GPX_NS),
            {"lat": format_coord(story.get("latitude")), "lon": format_coord(story.get("longitude"))},
        )
        add_text(wpt, "{{{}}}time".format(GPX_NS), utc_iso(story.get("Time")))
        add_text(wpt, "{{{}}}name".format(GPX_NS), "OysterX timeline point {}".format(story.get("Time")))
        label = city_label(city_index.get(story.get("CityIndex")))
        if label:
            add_text(wpt, "{{{}}}desc".format(GPX_NS), label)
        add_extensions(wpt, story, city_index.get(story.get("CityIndex")), extra=OrderedDict([
            ("timelinePointType", row.get("PointType")),
            ("timelineStatus", row.get("Status")),
        ]))

    trk = ET.SubElement(root, "{{{}}}trk".format(GPX_NS))
    add_text(trk, "{{{}}}name".format(GPX_NS), "OysterX Story Timeline")
    add_text(trk, "{{{}}}desc".format(GPX_NS), "All OXStory rows ordered by Unix-second Time")
    trkseg = ET.SubElement(trk, "{{{}}}trkseg".format(GPX_NS))
    for row in story_rows:
        trkpt = ET.SubElement(
            trkseg,
            "{{{}}}trkpt".format(GPX_NS),
            {"lat": format_coord(row.get("latitude")), "lon": format_coord(row.get("longitude"))},
        )
        add_text(trkpt, "{{{}}}time".format(GPX_NS), utc_iso(row.get("Time")))
        city = city_index.get(row.get("CityIndex"))
        if city:
            add_text(trkpt, "{{{}}}name".format(GPX_NS), city_label(city))
        add_extensions(trkpt, row, city)

    write_xml(root, output_path)


def format_coord(value):
    return "{:.12g}".format(float(value))


def format_coord6(value):
    return "{:.8f}".format(float(value)).rstrip("0").rstrip(".")


def add_extensions(parent, story_row, city, extra=None):
    ext = ET.SubElement(parent, "{{{}}}extensions".format(GPX_NS))
    add_text(ext, "sourceTable", "OXStory", OX_NS)
    add_text(ext, "timeUnixSeconds", story_row.get("Time"), OX_NS)
    add_text(ext, "status", story_row.get("Status"), OX_NS)
    add_text(ext, "cityIndex", story_row.get("CityIndex"), OX_NS)
    if city:
        city_elem = ET.SubElement(ext, "{{{}}}city".format(OX_NS))
        for key in ["CityIdx", "Province", "CountryIdx", "LandMark", "PostCard", "Stay", "Area", "BoughtLandmark"]:
            add_text(city_elem, key, city.get(key), OX_NS)
    else:
        add_text(ext, "cityLookup", "missing", OX_NS)
    if extra:
        for key, value in extra.items():
            add_text(ext, key, value, OX_NS)


def generate_preservation_xml(source_dir, output_path, inventory, user_conn, world_conn, memory_entries, extracted_media):
    root = ET.Element(
        "oysterxExport",
        {
            "version": "1",
            "createdUtc": utc_iso(int(dt.datetime.now(tz=dt.timezone.utc).timestamp())),
        },
    )
    source_files = ET.SubElement(root, "sourceFiles")
    for info in inventory.values():
        file_elem = ET.SubElement(
            source_files,
            "file",
            {
                "name": str(info["name"]),
                "path": str(info["path"]),
                "kind": str(info["kind"]),
                "sizeBytes": str(info["size_bytes"]),
                "sha256": str(info["sha256"]),
            },
        )
        if info["name"] == "memory":
            for entry in memory_entries:
                ET.SubElement(
                    file_elem,
                    "zipEntry",
                    {
                        "path": str(entry["path"]),
                        "sizeBytes": str(entry["size_bytes"]),
                        "compressedSizeBytes": str(entry["compressed_size_bytes"]),
                        "isDir": str(entry["is_dir"]).lower(),
                        "modified": str(entry["modified"]),
                    },
                )

    media_elem = ET.SubElement(root, "extractedMedia", {"count": str(len(extracted_media))})
    for media in extracted_media:
        ET.SubElement(
            media_elem,
            "media",
            {
                "archivePath": str(media["archive_path"]),
                "outputPath": str(media["output_path"]),
                "sizeBytes": str(media["size_bytes"]),
                "sha256": str(media["sha256"]),
            },
        )

    append_database_xml(root, "userDatabase", user_conn, USER_DB_TABLES, include_rows=True)
    if world_conn:
        append_database_xml(root, "worldDatabase", world_conn, WORLD_DB_TABLES, include_rows=True)

    write_xml(root, output_path)


def generate_visit_grid_exports(
    source_dir,
    output_dir,
    gpx_mode="single",
    points_per_file=DEFAULT_VISIT_GRID_POINTS_PER_FILE,
    fog_of_world=False,
    fog_points_per_file=DEFAULT_VISIT_GRID_POINTS_PER_FILE,
    fog_track_mode="tile-segments",
):
    if gpx_mode not in VISIT_GRID_GPX_MODES:
        raise ValueError("Unexpected visit-grid GPX mode: {}".format(gpx_mode))
    if fog_track_mode not in FOG_OF_WORLD_TRACK_MODES:
        raise ValueError("Unexpected Fog of World track mode: {}".format(fog_track_mode))
    if int(points_per_file) <= 0:
        raise ValueError("visit-grid points per file must be positive")
    points_per_file = int(points_per_file)

    gpx_path = os.path.join(output_dir, "oysterx_visit_grid.gpx")
    xml_path = os.path.join(output_dir, "oysterx_visit_grid.xml")
    parts_dir = os.path.join(output_dir, "oysterx_visit_grid_parts")
    parts_manifest_path = os.path.join(parts_dir, "manifest.json")
    fog_dir = os.path.join(output_dir, "oysterx_fog_of_world_gpx")
    fog_manifest_path = os.path.join(fog_dir, "manifest.json")
    prepare_visit_grid_gpx_outputs(gpx_path, parts_dir, gpx_mode, fog_dir, fog_of_world)
    stats = OrderedDict(
        [
            ("visit_grid_gpx_mode", gpx_mode),
            ("visit_grid_points_per_file", points_per_file),
            ("fog_of_world_enabled", bool(fog_of_world)),
            ("fog_of_world_points_per_file", int(fog_points_per_file)),
            ("fog_of_world_track_mode", fog_track_mode),
            ("tile_streams", 0),
            ("tile_records", 0),
            ("tile_visit_cells", 0),
            ("tile_stream_errors", 0),
            ("tile_time_min", None),
            ("tile_time_max", None),
            ("tile_lat_min", None),
            ("tile_lat_max", None),
            ("tile_lon_min", None),
            ("tile_lon_max", None),
        ]
    )
    tiles_path = os.path.join(source_dir, "tiles")
    if not os.path.exists(tiles_path):
        write_empty_visit_grid(gpx_path, xml_path, stats, gpx_mode, parts_dir, parts_manifest_path, points_per_file)
        if fog_of_world:
            fog_writer = FogOfWorldGpxWriter(fog_dir, fog_manifest_path, fog_points_per_file, fog_track_mode)
            fog_writer.close()
            stats["fog_of_world_gpx"] = fog_writer.manifest_summary()
        return stats

    gpx_writer = VisitGridGpxWriter(gpx_mode, gpx_path, parts_dir, parts_manifest_path, points_per_file)
    fog_writer = FogOfWorldGpxWriter(fog_dir, fog_manifest_path, fog_points_per_file, fog_track_mode) if fog_of_world else None
    try:
        with open(xml_path, "w", encoding="utf-8") as xml:
            xml.write('<?xml version="1.0" encoding="UTF-8"?>\n')
            xml.write('<oysterxVisitGrid version="1" subgridSize="64" source="tiles">\n')
            xml.write("  <projection>WebMercator z16 Morton TileIdx plus 64x64 LSB bitset</projection>\n")

            for stream in iter_tiles_streams(source_dir):
                stats["tile_streams"] += 1
                xml.write(
                    '  <stream index="{}" key={} high16="{}" sourceOffset="{}" compressedBytes="{}">\n'.format(
                        stream["stream_index"],
                        quoteattr(stream["key"]),
                        stream["high16"],
                        stream["source_offset"],
                        stream["compressed_len"],
                    )
                )
                try:
                    stream_stats = write_visit_stream(stream, gpx_writer, xml, fog_writer)
                    merge_visit_stats(stats, stream_stats)
                except Exception as exc:
                    stats["tile_stream_errors"] += 1
                    xml.write("    <error>{}</error>\n".format(escape(str(exc))))
                xml.write("  </stream>\n")

            xml.write("</oysterxVisitGrid>\n")
    finally:
        gpx_writer.close()
        if fog_writer:
            fog_writer.close()

    patch_visit_grid_root_attributes(xml_path, stats)
    stats["visit_grid_gpx_parts"] = gpx_writer.manifest_summary()
    if fog_writer:
        stats["fog_of_world_gpx"] = fog_writer.manifest_summary()
    return stats


def prepare_visit_grid_gpx_outputs(gpx_path, parts_dir, gpx_mode, fog_dir=None, fog_enabled=False):
    if gpx_mode == "split" and os.path.exists(gpx_path):
        os.remove(gpx_path)
    if gpx_mode in ("single", "split", "both") and os.path.isdir(parts_dir):
        for name in os.listdir(parts_dir):
            if name == "manifest.json" or (name.startswith("oysterx_visit_grid_part_") and name.endswith(".gpx")):
                os.remove(os.path.join(parts_dir, name))
    if gpx_mode in ("split", "both"):
        os.makedirs(parts_dir, exist_ok=True)
    if fog_dir and os.path.isdir(fog_dir):
        for name in os.listdir(fog_dir):
            if name == "manifest.json" or (name.startswith("oysterx_fog_of_world_part_") and name.endswith(".gpx")):
                os.remove(os.path.join(fog_dir, name))
    if fog_enabled and fog_dir:
        os.makedirs(fog_dir, exist_ok=True)


def write_empty_visit_grid(gpx_path, xml_path, stats, gpx_mode, parts_dir, parts_manifest_path, points_per_file):
    writer = VisitGridGpxWriter(gpx_mode, gpx_path, parts_dir, parts_manifest_path, points_per_file)
    writer.close()
    stats["visit_grid_gpx_parts"] = writer.manifest_summary()
    with open(xml_path, "w", encoding="utf-8") as xml:
        xml.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        xml.write('<oysterxVisitGrid version="1" subgridSize="64" source="tiles" streams="0" tileRecords="0" visitCells="0"/>\n')


class VisitGridGpxWriter:
    def __init__(self, mode, single_path, parts_dir, manifest_path, points_per_file):
        self.mode = mode
        self.single_path = single_path
        self.parts_dir = parts_dir
        self.manifest_path = manifest_path
        self.points_per_file = int(points_per_file)
        self.single_handle = None
        self.part_handle = None
        self.current_part = None
        self.total_waypoints = 0
        self.part_index = 0
        self.files = []
        if self.mode in ("single", "both"):
            self.single_handle = open(self.single_path, "w", encoding="utf-8")
            write_visit_gpx_header(self.single_handle, "OysterX visit grid export")

    def write_cell(self, stream, combined_tile_idx, local_tile_idx, tile_x, tile_y, bit_pos, timestamp, lat, lon):
        text = visit_cell_gpx_text(stream, combined_tile_idx, local_tile_idx, tile_x, tile_y, bit_pos, timestamp, lat, lon)
        if self.single_handle:
            self.single_handle.write(text)
        if self.mode in ("split", "both"):
            if self.part_handle is None or self.current_part["waypoints"] >= self.points_per_file:
                self._open_next_part()
            self.part_handle.write(text)
            self.current_part["waypoints"] += 1
            self.current_part["last_timestamp"] = timestamp
            if self.current_part["first_timestamp"] is None:
                self.current_part["first_timestamp"] = timestamp
            update_min_max(self.current_part, "lat_min", "lat_max", lat)
            update_min_max(self.current_part, "lon_min", "lon_max", lon)
        self.total_waypoints += 1

    def _open_next_part(self):
        self._close_current_part()
        self.part_index += 1
        filename = "oysterx_visit_grid_part_{:04d}.gpx".format(self.part_index)
        path = os.path.abspath(os.path.join(self.parts_dir, filename))
        self.part_handle = open(path, "w", encoding="utf-8")
        write_visit_gpx_header(self.part_handle, "OysterX visit grid export part {:04d}".format(self.part_index))
        self.current_part = OrderedDict(
            [
                ("index", self.part_index),
                ("filename", filename),
                ("path", path),
                ("waypoints", 0),
                ("first_timestamp", None),
                ("last_timestamp", None),
                ("lat_min", None),
                ("lat_max", None),
                ("lon_min", None),
                ("lon_max", None),
            ]
        )

    def _close_current_part(self):
        if not self.part_handle:
            return
        write_visit_gpx_footer(self.part_handle)
        self.part_handle.close()
        self.current_part["size_bytes"] = os.path.getsize(self.current_part["path"])
        self.files.append(self.current_part)
        self.part_handle = None
        self.current_part = None

    def close(self):
        self._close_current_part()
        if self.single_handle:
            write_visit_gpx_footer(self.single_handle)
            self.single_handle.close()
            self.single_handle = None
        if self.mode in ("split", "both"):
            self._write_manifest()

    def _write_manifest(self):
        os.makedirs(self.parts_dir, exist_ok=True)
        manifest = self.manifest_summary()
        manifest["created_utc"] = utc_iso(int(dt.datetime.now(tz=dt.timezone.utc).timestamp()))
        with open(self.manifest_path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, ensure_ascii=False)

    def manifest_summary(self):
        return OrderedDict(
            [
                ("mode", self.mode),
                ("parts_dir", os.path.abspath(self.parts_dir)),
                ("manifest_path", os.path.abspath(self.manifest_path)),
                ("max_waypoints_per_file", self.points_per_file),
                ("file_count", len(self.files)),
                ("total_waypoints", sum(item["waypoints"] for item in self.files)),
                ("files", self.files),
            ]
        )


def write_visit_gpx_header(handle, name):
    handle.write('<?xml version="1.0" encoding="UTF-8"?>\n')
    handle.write(
        '<gpx xmlns="{}" xmlns:ox="{}" version="1.1" creator="convert_oysterx.py">\n'.format(
            GPX_NS, OX_NS
        )
    )
    handle.write(
        "  <metadata><name>{}</name><desc>Decoded from tiles zlib SQLite streams; cells are 1/64 of a Web Mercator z16 tile.</desc></metadata>\n".format(
            escape(name)
        )
    )


def write_visit_gpx_footer(handle):
    handle.write("</gpx>\n")


def visit_cell_gpx_text(stream, combined_tile_idx, local_tile_idx, tile_x, tile_y, bit_pos, timestamp, lat, lon):
    parts = ['  <wpt lat="{}" lon="{}">'.format(format_coord6(lat), format_coord6(lon))]
    time_text = utc_iso(timestamp) if timestamp else None
    if time_text:
        parts.append("<time>{}</time>".format(time_text))
    parts.append("<name>tile {} bit {}</name>".format(combined_tile_idx, bit_pos))
    parts.append("<extensions>")
    parts.append("<ox:sourceTable>tiles/OXDB_Tile</ox:sourceTable>")
    parts.append("<ox:streamKey>{}</ox:streamKey>".format(escape(stream["key"])))
    parts.append("<ox:combinedTileIdx>{}</ox:combinedTileIdx>".format(combined_tile_idx))
    parts.append("<ox:localTileIdx>{}</ox:localTileIdx>".format(local_tile_idx))
    parts.append("<ox:tileX>{}</ox:tileX><ox:tileY>{}</ox:tileY>".format(tile_x, tile_y))
    parts.append("<ox:bitPosition>{}</ox:bitPosition>".format(bit_pos))
    parts.append("<ox:subgridSize>64</ox:subgridSize>")
    parts.append("<ox:timestampUnixSeconds>{}</ox:timestampUnixSeconds>".format(safe_text(timestamp)))
    parts.append("</extensions></wpt>\n")
    return "".join(parts)


class FogOfWorldGpxWriter:
    def __init__(self, parts_dir, manifest_path, points_per_file, track_mode="tile-segments"):
        self.parts_dir = parts_dir
        self.manifest_path = manifest_path
        self.points_per_file = int(points_per_file)
        self.track_mode = track_mode
        if self.points_per_file <= 0:
            raise ValueError("Fog of World points per file must be positive")
        if self.track_mode not in FOG_OF_WORLD_TRACK_MODES:
            raise ValueError("Unexpected Fog of World track mode: {}".format(self.track_mode))
        self.part_handle = None
        self.current_part = None
        self.part_index = 0
        self.files = []
        self.total_source_cells = 0
        self.total_track_points = 0
        self.synthetic_track_points = 0
        self.segment_count = 0
        os.makedirs(self.parts_dir, exist_ok=True)

    def write_tile_segment(self, stream, combined_tile_idx, local_tile_idx, tile_x, tile_y, timestamp, cells):
        if not cells:
            return
        if self.track_mode == "cell-segments":
            self.write_cell_segments(timestamp, cells)
            return
        if self.part_handle is None or self.current_part["source_cells"] + len(cells) > self.points_per_file:
            self._open_next_part()
        track_points = list(cells)
        synthetic_count = 0
        if len(track_points) == 1:
            lat, lon, bit_pos = track_points[0]
            track_points.append((lat, lon + synthetic_lon_offset(lat), bit_pos))
            synthetic_count = 1
        self.part_handle.write("  <trk>\n")
        self.part_handle.write("    <name>tile {} ({})</name>\n".format(combined_tile_idx, escape(stream["key"])))
        self.part_handle.write("    <extensions>")
        self.part_handle.write("<ox:sourceTable>tiles/OXDB_Tile</ox:sourceTable>")
        self.part_handle.write("<ox:combinedTileIdx>{}</ox:combinedTileIdx>".format(combined_tile_idx))
        self.part_handle.write("<ox:localTileIdx>{}</ox:localTileIdx>".format(local_tile_idx))
        self.part_handle.write("<ox:tileX>{}</ox:tileX><ox:tileY>{}</ox:tileY>".format(tile_x, tile_y))
        self.part_handle.write("<ox:timestampUnixSeconds>{}</ox:timestampUnixSeconds>".format(safe_text(timestamp)))
        self.part_handle.write("<ox:sourceCellCount>{}</ox:sourceCellCount>".format(len(cells)))
        self.part_handle.write("<ox:syntheticTrackPoints>{}</ox:syntheticTrackPoints>".format(synthetic_count))
        self.part_handle.write("</extensions>\n")
        self.part_handle.write("    <trkseg>\n")
        time_text = utc_iso(timestamp) if timestamp else None
        for index, (lat, lon, bit_pos) in enumerate(track_points):
            self.part_handle.write('      <trkpt lat="{}" lon="{}">'.format(format_coord6(lat), format_coord6(lon)))
            if time_text:
                self.part_handle.write("<time>{}</time>".format(time_text))
            self.part_handle.write("<extensions>")
            self.part_handle.write("<ox:bitPosition>{}</ox:bitPosition>".format(bit_pos))
            if index >= len(cells):
                self.part_handle.write("<ox:synthetic>true</ox:synthetic>")
            self.part_handle.write("</extensions></trkpt>\n")
        self.part_handle.write("    </trkseg>\n")
        self.part_handle.write("  </trk>\n")
        self.current_part["source_cells"] += len(cells)
        self.current_part["track_points"] += len(track_points)
        self.current_part["synthetic_track_points"] += synthetic_count
        self.current_part["segment_count"] += 1
        if self.current_part["first_timestamp"] is None:
            self.current_part["first_timestamp"] = timestamp
        self.current_part["last_timestamp"] = timestamp
        for lat, lon, _bit_pos in cells:
            update_min_max(self.current_part, "lat_min", "lat_max", lat)
            update_min_max(self.current_part, "lon_min", "lon_max", lon)
        self.total_source_cells += len(cells)
        self.total_track_points += len(track_points)
        self.synthetic_track_points += synthetic_count
        self.segment_count += 1

    def write_cell_segments(self, timestamp, cells):
        for lat, lon, _bit_pos in cells:
            if self.part_handle is None or self.current_part["source_cells"] >= self.points_per_file:
                self._open_next_part()
            second_lon = lon + synthetic_lon_offset(lat)
            time_text = utc_iso(timestamp) if timestamp else None
            self.part_handle.write("    <trkseg>\n")
            self.part_handle.write('      <trkpt lat="{}" lon="{}">'.format(format_coord6(lat), format_coord6(lon)))
            if time_text:
                self.part_handle.write("<time>{}</time>".format(time_text))
            self.part_handle.write("</trkpt>\n")
            self.part_handle.write('      <trkpt lat="{}" lon="{}">'.format(format_coord6(lat), format_coord6(second_lon)))
            if time_text:
                self.part_handle.write("<time>{}</time>".format(time_text))
            self.part_handle.write("</trkpt>\n")
            self.part_handle.write("    </trkseg>\n")
            self.current_part["source_cells"] += 1
            self.current_part["track_points"] += 2
            self.current_part["synthetic_track_points"] += 1
            self.current_part["segment_count"] += 1
            if self.current_part["first_timestamp"] is None:
                self.current_part["first_timestamp"] = timestamp
            self.current_part["last_timestamp"] = timestamp
            update_min_max(self.current_part, "lat_min", "lat_max", lat)
            update_min_max(self.current_part, "lon_min", "lon_max", lon)
            self.total_source_cells += 1
            self.total_track_points += 2
            self.synthetic_track_points += 1
            self.segment_count += 1

    def _open_next_part(self):
        self._close_current_part()
        self.part_index += 1
        filename = "oysterx_fog_of_world_part_{:04d}.gpx".format(self.part_index)
        path = os.path.abspath(os.path.join(self.parts_dir, filename))
        self.part_handle = open(path, "w", encoding="utf-8")
        write_visit_gpx_header(self.part_handle, "OysterX Fog of World import part {:04d}".format(self.part_index))
        if self.track_mode == "cell-segments":
            self.part_handle.write("  <trk>\n")
            self.part_handle.write("    <name>OysterX isolated visit-grid cells part {:04d}</name>\n".format(self.part_index))
            self.part_handle.write("    <extensions><ox:trackMode>cell-segments</ox:trackMode></extensions>\n")
        self.current_part = OrderedDict(
            [
                ("index", self.part_index),
                ("filename", filename),
                ("path", path),
                ("source_cells", 0),
                ("track_points", 0),
                ("synthetic_track_points", 0),
                ("segment_count", 0),
                ("first_timestamp", None),
                ("last_timestamp", None),
                ("lat_min", None),
                ("lat_max", None),
                ("lon_min", None),
                ("lon_max", None),
            ]
        )

    def _close_current_part(self):
        if not self.part_handle:
            return
        if self.track_mode == "cell-segments":
            self.part_handle.write("  </trk>\n")
        write_visit_gpx_footer(self.part_handle)
        self.part_handle.close()
        self.current_part["size_bytes"] = os.path.getsize(self.current_part["path"])
        self.files.append(self.current_part)
        self.part_handle = None
        self.current_part = None

    def close(self):
        self._close_current_part()
        self._write_manifest()

    def _write_manifest(self):
        manifest = self.manifest_summary()
        manifest["created_utc"] = utc_iso(int(dt.datetime.now(tz=dt.timezone.utc).timestamp()))
        with open(self.manifest_path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, ensure_ascii=False)

    def manifest_summary(self):
        return OrderedDict(
            [
                ("parts_dir", os.path.abspath(self.parts_dir)),
                ("manifest_path", os.path.abspath(self.manifest_path)),
                ("track_mode", self.track_mode),
                ("max_source_cells_per_file", self.points_per_file),
                ("file_count", len(self.files)),
                ("total_source_cells", self.total_source_cells),
                ("total_track_points", self.total_track_points),
                ("synthetic_track_points", self.synthetic_track_points),
                ("segment_count", self.segment_count),
                ("files", self.files),
            ]
        )


def synthetic_lon_offset(lat):
    import math

    meters = 0.2
    meters_per_degree = max(1.0, 111320.0 * math.cos(math.radians(float(lat))))
    return meters / meters_per_degree


def generate_fog_of_world_story_exports(
    story_rows,
    output_dir,
    points_per_file=DEFAULT_STORY_POINTS_PER_FILE,
    max_gap_seconds=DEFAULT_STORY_SPLIT_MAX_GAP_SECONDS,
    max_distance_meters=DEFAULT_STORY_SPLIT_MAX_DISTANCE_METERS,
):
    parts_dir = os.path.join(output_dir, "oysterx_fog_of_world_story_gpx")
    manifest_path = os.path.join(parts_dir, "manifest.json")
    if os.path.isdir(parts_dir):
        for name in os.listdir(parts_dir):
            if name == "manifest.json" or (name.startswith("oysterx_fog_of_world_story_part_") and name.endswith(".gpx")):
                os.remove(os.path.join(parts_dir, name))
    writer = FogOfWorldStoryGpxWriter(
        parts_dir,
        manifest_path,
        points_per_file,
        max_gap_seconds,
        max_distance_meters,
    )
    writer.write_story_rows(story_rows)
    writer.close()
    return OrderedDict([("fog_of_world_story_gpx", writer.manifest_summary())])


class FogOfWorldStoryGpxWriter:
    def __init__(self, parts_dir, manifest_path, points_per_file, max_gap_seconds, max_distance_meters):
        self.parts_dir = parts_dir
        self.manifest_path = manifest_path
        self.points_per_file = int(points_per_file)
        self.max_gap_seconds = int(max_gap_seconds)
        self.max_distance_meters = float(max_distance_meters)
        if self.points_per_file <= 0:
            raise ValueError("Fog of World story points per file must be positive")
        self.part_handle = None
        self.current_part = None
        self.part_index = 0
        self.segment_index = 0
        self.files = []
        self.source_points = 0
        self.track_points = 0
        self.synthetic_track_points = 0
        self.segment_count = 0
        self.split_by_time_count = 0
        self.split_by_distance_count = 0
        os.makedirs(self.parts_dir, exist_ok=True)

    def write_story_rows(self, story_rows):
        segment = []
        previous = None
        for row in sorted(story_rows, key=lambda item: item.get("Time") or 0):
            if not story_row_has_valid_coordinates(row):
                continue
            if previous and self._should_split(previous, row):
                self.write_segment(segment)
                segment = []
            segment.append(row)
            previous = row
        self.write_segment(segment)

    def _should_split(self, previous, current):
        split = False
        time_gap = int(current.get("Time")) - int(previous.get("Time"))
        if time_gap > self.max_gap_seconds:
            self.split_by_time_count += 1
            split = True
        distance = story_row_distance_meters(previous, current)
        if distance > self.max_distance_meters:
            self.split_by_distance_count += 1
            split = True
        return split

    def write_segment(self, segment):
        if not segment:
            return
        offset = 0
        while offset < len(segment):
            if self.part_handle is None or self.current_part["source_points"] >= self.points_per_file:
                self._open_next_part()
            remaining = self.points_per_file - self.current_part["source_points"]
            chunk = segment[offset : offset + remaining]
            self._write_segment_chunk(chunk)
            offset += len(chunk)

    def _write_segment_chunk(self, segment):
        if not segment:
            return
        self.segment_index += 1
        self.segment_count += 1
        synthetic_count = 0
        self.part_handle.write("  <trk>\n")
        self.part_handle.write("    <name>OysterX Story segment {:05d}</name>\n".format(self.segment_index))
        self.part_handle.write("    <extensions>")
        self.part_handle.write("<ox:sourceTable>OXStory</ox:sourceTable>")
        self.part_handle.write("<ox:sourcePointCount>{}</ox:sourcePointCount>".format(len(segment)))
        self.part_handle.write("<ox:orderedBy>Time</ox:orderedBy>")
        self.part_handle.write("</extensions>\n")
        self.part_handle.write("    <trkseg>\n")
        for row in segment:
            self._write_story_trkpt(row, synthetic=False)
        if len(segment) == 1:
            self._write_story_trkpt(segment[0], synthetic=True)
            synthetic_count = 1
        self.part_handle.write("    </trkseg>\n")
        self.part_handle.write("  </trk>\n")

        source_count = len(segment)
        track_count = source_count + synthetic_count
        self.current_part["source_points"] += source_count
        self.current_part["track_points"] += track_count
        self.current_part["synthetic_track_points"] += synthetic_count
        self.current_part["segment_count"] += 1
        first_time = segment[0].get("Time")
        last_time = segment[-1].get("Time")
        if self.current_part["first_timestamp"] is None:
            self.current_part["first_timestamp"] = first_time
        self.current_part["last_timestamp"] = last_time
        for row in segment:
            update_min_max(self.current_part, "lat_min", "lat_max", row.get("latitude"))
            update_min_max(self.current_part, "lon_min", "lon_max", row.get("longitude"))
        self.source_points += source_count
        self.track_points += track_count
        self.synthetic_track_points += synthetic_count

    def _write_story_trkpt(self, row, synthetic):
        lat = float(row.get("latitude"))
        lon = float(row.get("longitude"))
        if synthetic:
            lon += synthetic_lon_offset(lat)
        self.part_handle.write('      <trkpt lat="{}" lon="{}">'.format(format_story_coord(lat), format_story_coord(lon)))
        if row.get("Time") is not None:
            self.part_handle.write("<time>{}</time>".format(utc_iso(row.get("Time"))))
        self.part_handle.write("<extensions>")
        self.part_handle.write("<ox:sourceTable>OXStory</ox:sourceTable>")
        self.part_handle.write("<ox:timeUnixSeconds>{}</ox:timeUnixSeconds>".format(safe_text(row.get("Time"))))
        self.part_handle.write("<ox:cityIndex>{}</ox:cityIndex>".format(safe_text(row.get("CityIndex"))))
        self.part_handle.write("<ox:status>{}</ox:status>".format(safe_text(row.get("Status"))))
        if synthetic:
            self.part_handle.write("<ox:synthetic>true</ox:synthetic>")
        self.part_handle.write("</extensions></trkpt>\n")

    def _open_next_part(self):
        self._close_current_part()
        self.part_index += 1
        filename = "oysterx_fog_of_world_story_part_{:04d}.gpx".format(self.part_index)
        path = os.path.abspath(os.path.join(self.parts_dir, filename))
        self.part_handle = open(path, "w", encoding="utf-8")
        write_visit_gpx_header(self.part_handle, "OysterX Story chronological import part {:04d}".format(self.part_index))
        self.current_part = OrderedDict(
            [
                ("index", self.part_index),
                ("filename", filename),
                ("path", path),
                ("source_points", 0),
                ("track_points", 0),
                ("synthetic_track_points", 0),
                ("segment_count", 0),
                ("first_timestamp", None),
                ("last_timestamp", None),
                ("lat_min", None),
                ("lat_max", None),
                ("lon_min", None),
                ("lon_max", None),
            ]
        )

    def _close_current_part(self):
        if not self.part_handle:
            return
        write_visit_gpx_footer(self.part_handle)
        self.part_handle.close()
        self.current_part["size_bytes"] = os.path.getsize(self.current_part["path"])
        self.files.append(self.current_part)
        self.part_handle = None
        self.current_part = None

    def close(self):
        self._close_current_part()
        self._write_manifest()

    def _write_manifest(self):
        manifest = self.manifest_summary()
        manifest["created_utc"] = utc_iso(int(dt.datetime.now(tz=dt.timezone.utc).timestamp()))
        with open(self.manifest_path, "w", encoding="utf-8") as handle:
            json.dump(manifest, handle, indent=2, ensure_ascii=False)

    def manifest_summary(self):
        return OrderedDict(
            [
                ("parts_dir", os.path.abspath(self.parts_dir)),
                ("manifest_path", os.path.abspath(self.manifest_path)),
                ("source_table", "OXStory"),
                ("ordered_by", "Time"),
                ("max_source_points_per_file", self.points_per_file),
                ("split_max_gap_seconds", self.max_gap_seconds),
                ("split_max_distance_meters", self.max_distance_meters),
                ("file_count", len(self.files)),
                ("source_points", self.source_points),
                ("track_points", self.track_points),
                ("synthetic_track_points", self.synthetic_track_points),
                ("segment_count", self.segment_count),
                ("split_by_time_count", self.split_by_time_count),
                ("split_by_distance_count", self.split_by_distance_count),
                ("files", self.files),
            ]
        )


def format_story_coord(value):
    return "{:.15g}".format(float(value))


def story_row_has_valid_coordinates(row):
    lat = row.get("latitude")
    lon = row.get("longitude")
    if lat is None or lon is None:
        return False
    try:
        return -90 <= float(lat) <= 90 and -180 <= float(lon) <= 180
    except (TypeError, ValueError):
        return False


def story_row_distance_meters(first, second):
    import math

    lat1 = math.radians(float(first.get("latitude")))
    lon1 = math.radians(float(first.get("longitude")))
    lat2 = math.radians(float(second.get("latitude")))
    lon2 = math.radians(float(second.get("longitude")))
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    hav = math.sin(dlat / 2.0) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2
    return 2.0 * 6371000.0 * math.asin(min(1.0, math.sqrt(hav)))


@contextmanager
def open_tile_rows(data):
    query = "SELECT TileIdx, TileData, Timestamp FROM OXDB_Tile ORDER BY TileIdx"
    if hasattr(sqlite3.Connection, "deserialize"):
        with closing(sqlite3.connect(":memory:")) as conn:
            conn.row_factory = sqlite3.Row
            try:
                conn.deserialize(data)
                rows = conn.execute(query)
            except sqlite3.OperationalError:
                # WAL databases can deserialize but fail on the first read.
                pass
            else:
                yield rows
                return

    # Close the writer before SQLite opens the file to avoid Windows sharing violations.
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "tiles.sqlite"
        path.write_bytes(data)
        with closing(sqlite3.connect(path)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn.execute(query)


def write_visit_stream(stream, gpx_writer, xml_handle, fog_writer=None):
    stats = OrderedDict(
        [
            ("tile_records", 0),
            ("tile_visit_cells", 0),
            ("tile_time_min", None),
            ("tile_time_max", None),
            ("tile_lat_min", None),
            ("tile_lat_max", None),
            ("tile_lon_min", None),
            ("tile_lon_max", None),
        ]
    )
    with open_tile_rows(stream["decompressed_bytes"]) as rows:
        for row in rows:
            write_visit_tile(stream, row, gpx_writer, xml_handle, stats, fog_writer)
    return stats


def write_visit_tile(stream, row, gpx_writer, xml_handle, stats, fog_writer=None):
    local_tile_idx = int(row["TileIdx"])
    combined_tile_idx = (int(stream["high16"]) << 16) | local_tile_idx
    tile_x, tile_y = morton_decode_16(combined_tile_idx)
    timestamp = row["Timestamp"]
    tile_data = row["TileData"] or b""
    bit_count = sum(1 for _ in iter_set_bits_lsb(tile_data))
    stats["tile_records"] += 1
    update_min_max(stats, "tile_time_min", "tile_time_max", timestamp)
    xml_handle.write(
        '    <tile combinedTileIdx="{}" localTileIdx="{}" tileX="{}" tileY="{}" timestamp="{}" setBits="{}" tileDataHex="{}"/>\n'.format(
            combined_tile_idx,
            local_tile_idx,
            tile_x,
            tile_y,
            safe_text(timestamp),
            bit_count,
            tile_data.hex(),
        )
    )
    if bit_count == 0:
        return
    fog_cells = []
    for bit_pos in iter_set_bits_lsb(tile_data):
        if bit_pos >= 4096:
            continue
        lat, lon = visit_cell_center_lat_lon(tile_x, tile_y, bit_pos)
        update_min_max(stats, "tile_lat_min", "tile_lat_max", lat)
        update_min_max(stats, "tile_lon_min", "tile_lon_max", lon)
        stats["tile_visit_cells"] += 1
        gpx_writer.write_cell(stream, combined_tile_idx, local_tile_idx, tile_x, tile_y, bit_pos, timestamp, lat, lon)
        if fog_writer:
            fog_cells.append((lat, lon, bit_pos))
    if fog_writer:
        fog_writer.write_tile_segment(stream, combined_tile_idx, local_tile_idx, tile_x, tile_y, timestamp, fog_cells)


def update_min_max(stats, min_key, max_key, value):
    if value is None:
        return
    if stats[min_key] is None or value < stats[min_key]:
        stats[min_key] = value
    if stats[max_key] is None or value > stats[max_key]:
        stats[max_key] = value


def merge_visit_stats(total, stream_stats):
    for key in ["tile_records", "tile_visit_cells"]:
        if key in stream_stats:
            total[key] += stream_stats[key]
    for min_key, max_key in [
        ("tile_time_min", "tile_time_max"),
        ("tile_lat_min", "tile_lat_max"),
        ("tile_lon_min", "tile_lon_max"),
    ]:
        update_min_max(total, min_key, max_key, stream_stats.get(min_key))
        update_min_max(total, min_key, max_key, stream_stats.get(max_key))


def patch_visit_grid_root_attributes(xml_path, stats):
    with open(xml_path, "r", encoding="utf-8") as handle:
        text = handle.read()
    old = '<oysterxVisitGrid version="1" subgridSize="64" source="tiles">'
    new = (
        '<oysterxVisitGrid version="1" subgridSize="64" source="tiles" streams="{}" '
        'tileRecords="{}" visitCells="{}" tileTimeMin="{}" tileTimeMax="{}">'.format(
            stats["tile_streams"],
            stats["tile_records"],
            stats["tile_visit_cells"],
            safe_text(stats["tile_time_min"]),
            safe_text(stats["tile_time_max"]),
        )
    )
    if old in text:
        text = text.replace(old, new, 1)
    with open(xml_path, "w", encoding="utf-8") as handle:
        handle.write(text)


def append_database_xml(parent, elem_name, conn, preferred_tables, include_rows):
    db_elem = ET.SubElement(parent, elem_name)
    schema_elem = ET.SubElement(db_elem, "schema")
    for item in fetch_schema(conn):
        schema_item = ET.SubElement(
            schema_elem,
            "item",
            {
                "type": safe_text(item.get("type")),
                "name": safe_text(item.get("name")),
                "table": safe_text(item.get("tbl_name")),
            },
        )
        if item.get("sql") is not None:
            schema_item.text = str(item.get("sql"))

    all_tables = [row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    ordered_tables = []
    for table in preferred_tables:
        if table in all_tables and table not in ordered_tables:
            ordered_tables.append(table)
    for table in all_tables:
        if table not in ordered_tables:
            ordered_tables.append(table)

    for table in ordered_tables:
        table_elem = ET.SubElement(db_elem, "table", {"name": table, "rows": str(fetch_table_count(conn, table))})
        columns_elem = ET.SubElement(table_elem, "columns")
        for col in conn.execute("PRAGMA table_info({})".format(quote_identifier(table))):
            ET.SubElement(
                columns_elem,
                "column",
                {
                    "name": safe_text(col["name"]),
                    "type": safe_text(col["type"]),
                    "notNull": str(bool(col["notnull"])).lower(),
                    "primaryKeyPosition": safe_text(col["pk"]),
                },
            )
        if include_rows:
            rows_elem = ET.SubElement(table_elem, "rows")
            order_by = default_order_by(table)
            for row in fetch_all(conn, table, order_by):
                add_raw_row(rows_elem, "row", row)
        else:
            table_elem.set("rowExport", "omitted")
            table_elem.set("rowExportReason", "world database contains offline map tile/cache data, not user migration records")


def default_order_by(table):
    if table in ("OXStory", "OXTimeLinePoint"):
        return "Time"
    if table == "OXCity":
        return "CityIdx, CountryIdx, Province"
    if table == "OXTrip":
        return "TripIdx"
    if table == "OXTripNode":
        return "TripNodeIdx"
    if table == "OXPhoto":
        return "PhotoIdx"
    if table == "OXLandmark":
        return "ID"
    return None


def write_xml(root, output_path):
    rough = ET.tostring(root, encoding="utf-8")
    parsed = minidom.parseString(rough)
    pretty = parsed.toprettyxml(indent="  ", encoding="utf-8")
    with open(output_path, "wb") as handle:
        handle.write(pretty)


def compute_summary(source_dir, output_dir, inventory, user_conn, world_conn, memory_entries, extracted_media):
    story_rows = fetch_all(user_conn, "OXStory", "Time")
    timeline_rows = fetch_all(user_conn, "OXTimeLinePoint", "Time")
    city_rows = fetch_all(user_conn, "OXCity", default_order_by("OXCity"))
    city_index = build_city_index(city_rows)
    story_times = [row.get("Time") for row in story_rows if row.get("Time") is not None]
    invalid_coords = [
        row for row in story_rows
        if row.get("latitude") is None
        or row.get("longitude") is None
        or not (-90 <= float(row.get("latitude")) <= 90)
        or not (-180 <= float(row.get("longitude")) <= 180)
    ]
    non_increasing = 0
    for previous, current in zip(story_times, story_times[1:]):
        if current <= previous:
            non_increasing += 1
    missing_city = [row for row in story_rows if row.get("CityIndex") not in city_index]
    future_after_backup = [row for row in story_rows if row.get("Time") and int(row["Time"]) > 1783103999]

    status_counts = {}
    for row in story_rows:
        key = str(row.get("Status"))
        status_counts[key] = status_counts.get(key, 0) + 1

    table_counts = OrderedDict()
    for table in USER_DB_TABLES:
        table_counts[table] = fetch_table_count(user_conn, table)
    world_counts = OrderedDict()
    if world_conn:
        for table in WORLD_DB_TABLES:
            world_counts[table] = fetch_table_count(world_conn, table)

    summary = OrderedDict()
    summary["source_dir"] = os.path.abspath(source_dir)
    summary["output_dir"] = os.path.abspath(output_dir)
    summary["source_files"] = inventory
    summary["user_table_counts"] = table_counts
    summary["world_table_counts"] = world_counts
    summary["story_points"] = len(story_rows)
    summary["gpx_track_points"] = len(story_rows)
    summary["timeline_points"] = len(timeline_rows)
    summary["gpx_waypoints"] = count_timeline_rows_with_story(timeline_rows, story_rows)
    summary["city_rows"] = len(city_rows)
    summary["story_points_without_city_match"] = len(missing_city)
    summary["invalid_coordinate_points"] = len(invalid_coords)
    summary["non_increasing_time_points"] = non_increasing
    summary["future_after_2026_07_03_points"] = len(future_after_backup)
    summary["story_status_counts"] = status_counts
    summary["time_min"] = min(story_times) if story_times else None
    summary["time_max"] = max(story_times) if story_times else None
    summary["time_min_utc"] = utc_display(min(story_times)) if story_times else ""
    summary["time_max_utc"] = utc_display(max(story_times)) if story_times else ""
    summary["memory_zip_entries"] = memory_entries
    summary["extracted_media"] = extracted_media
    summary["outputs"] = OrderedDict(
        [
            ("gpx", os.path.abspath(os.path.join(output_dir, "oysterx_export.gpx"))),
            ("visit_grid_gpx", os.path.abspath(os.path.join(output_dir, "oysterx_visit_grid.gpx"))),
            ("visit_grid_gpx_parts_dir", os.path.abspath(os.path.join(output_dir, "oysterx_visit_grid_parts"))),
            (
                "visit_grid_gpx_parts_manifest",
                os.path.abspath(os.path.join(output_dir, "oysterx_visit_grid_parts", "manifest.json")),
            ),
            ("fog_of_world_gpx_dir", os.path.abspath(os.path.join(output_dir, "oysterx_fog_of_world_gpx"))),
            (
                "fog_of_world_gpx_manifest",
                os.path.abspath(os.path.join(output_dir, "oysterx_fog_of_world_gpx", "manifest.json")),
            ),
            ("fog_of_world_story_gpx_dir", os.path.abspath(os.path.join(output_dir, "oysterx_fog_of_world_story_gpx"))),
            (
                "fog_of_world_story_gpx_manifest",
                os.path.abspath(os.path.join(output_dir, "oysterx_fog_of_world_story_gpx", "manifest.json")),
            ),
            ("xml", os.path.abspath(os.path.join(output_dir, "oysterx_full.xml"))),
            ("visit_grid_xml", os.path.abspath(os.path.join(output_dir, "oysterx_visit_grid.xml"))),
            ("report", os.path.abspath(os.path.join(output_dir, "conversion_report.md"))),
            ("summary_json", os.path.abspath(os.path.join(output_dir, "conversion_summary.json"))),
        ]
    )
    return summary


def count_timeline_rows_with_story(timeline_rows, story_rows):
    story_times = {row.get("Time") for row in story_rows}
    return sum(1 for row in timeline_rows if row.get("Time") in story_times)


def validate_outputs(summary):
    gpx_path = summary["outputs"]["gpx"]
    xml_path = summary["outputs"]["xml"]
    visit_grid_gpx_path = summary["outputs"].get("visit_grid_gpx")
    visit_grid_xml_path = summary["outputs"].get("visit_grid_xml")
    visit_grid_parts_manifest = summary["outputs"].get("visit_grid_gpx_parts_manifest")
    fog_manifest_path = summary["outputs"].get("fog_of_world_gpx_manifest")
    fog_story_manifest_path = summary["outputs"].get("fog_of_world_story_gpx_manifest")
    gpx_root = ET.parse(gpx_path).getroot()
    xml_root = ET.parse(xml_path).getroot()
    trkpts = gpx_root.findall(".//{{{}}}trkpt".format(GPX_NS))
    wpts = gpx_root.findall(".//{{{}}}wpt".format(GPX_NS))
    visit_grid_wpt_count = count_gpx_waypoints_streaming(visit_grid_gpx_path) if visit_grid_gpx_path and os.path.exists(visit_grid_gpx_path) else 0
    split_validation = validate_visit_grid_parts(visit_grid_parts_manifest, summary.get("tile_visit_cells", 0))
    fog_validation = validate_fog_of_world_parts(fog_manifest_path, summary.get("tile_visit_cells", 0))
    fog_story_validation = validate_fog_of_world_story_parts(fog_story_manifest_path, summary.get("story_points", 0))
    visit_grid_xml_ok = False
    if visit_grid_xml_path and os.path.exists(visit_grid_xml_path):
        visit_grid_xml_ok = ET.parse(visit_grid_xml_path).getroot().tag == "oysterxVisitGrid"
    checks = OrderedDict()
    checks["gpx_xml_parse_ok"] = gpx_root.tag == "{{{}}}gpx".format(GPX_NS)
    checks["preservation_xml_parse_ok"] = xml_root.tag == "oysterxExport"
    checks["visit_grid_gpx_parse_ok"] = (
        bool(visit_grid_gpx_path and os.path.exists(visit_grid_gpx_path))
        if summary.get("visit_grid_gpx_mode", "single") in ("single", "both")
        else None
    )
    checks["visit_grid_xml_parse_ok"] = visit_grid_xml_ok
    checks["tile_stream_errors"] = summary.get("tile_stream_errors", 0)
    checks["gpx_track_point_count"] = len(trkpts)
    checks["gpx_waypoint_count"] = len(wpts)
    checks["visit_grid_waypoint_count"] = visit_grid_wpt_count
    checks["visit_grid_split_file_count"] = split_validation["file_count"]
    checks["visit_grid_split_waypoint_count"] = split_validation["waypoint_count"]
    checks["fog_of_world_file_count"] = fog_validation["file_count"]
    checks["fog_of_world_source_cell_count"] = fog_validation["source_cell_count"]
    checks["fog_of_world_track_point_count"] = fog_validation["track_point_count"]
    checks["fog_of_world_segment_count"] = fog_validation["segment_count"]
    checks["fog_of_world_story_file_count"] = fog_story_validation["file_count"]
    checks["fog_of_world_story_source_point_count"] = fog_story_validation["source_point_count"]
    checks["fog_of_world_story_track_point_count"] = fog_story_validation["track_point_count"]
    checks["fog_of_world_story_segment_count"] = fog_story_validation["segment_count"]
    checks["gpx_track_points_match_story"] = len(trkpts) == summary["story_points"]
    checks["gpx_waypoints_match_timeline"] = len(wpts) == summary["gpx_waypoints"]
    checks["visit_grid_waypoints_match_cells"] = (
        visit_grid_wpt_count == summary.get("tile_visit_cells", 0)
        if visit_grid_gpx_path and os.path.exists(visit_grid_gpx_path)
        else None
    )
    split_expected = summary.get("visit_grid_gpx_mode") in ("split", "both")
    fog_expected = bool(summary.get("fog_of_world_enabled"))
    fog_story_expected = bool(summary.get("fog_of_world_story_enabled"))
    checks["visit_grid_split_manifest_parse_ok"] = split_validation["manifest_parse_ok"] if split_expected else None
    checks["visit_grid_split_files_parse_ok"] = split_validation["files_parse_ok"] if split_expected else None
    checks["visit_grid_split_waypoints_match_cells"] = (
        split_validation["waypoint_count"] == summary.get("tile_visit_cells", 0)
        if split_expected
        else None
    )
    checks["fog_of_world_manifest_parse_ok"] = fog_validation["manifest_parse_ok"] if fog_expected else None
    checks["fog_of_world_files_parse_ok"] = fog_validation["files_parse_ok"] if fog_expected else None
    checks["fog_of_world_source_cells_match"] = (
        fog_validation["source_cell_count"] == summary.get("tile_visit_cells", 0)
        if fog_expected
        else None
    )
    checks["fog_of_world_story_manifest_parse_ok"] = fog_story_validation["manifest_parse_ok"] if fog_story_expected else None
    checks["fog_of_world_story_files_parse_ok"] = fog_story_validation["files_parse_ok"] if fog_story_expected else None
    checks["fog_of_world_story_source_points_match"] = (
        fog_story_validation["source_point_count"] == summary.get("story_points", 0)
        if fog_story_expected
        else None
    )
    checks["valid_coordinate_points"] = summary["invalid_coordinate_points"] == 0
    checks["valid_visit_grid_coordinates"] = visit_grid_coordinates_in_range(summary)
    checks["strictly_increasing_time"] = summary["non_increasing_time_points"] == 0
    checks["timestamps_not_after_backup_date"] = summary["future_after_2026_07_03_points"] == 0
    summary["validation"] = checks
    return checks


def count_gpx_waypoints_streaming(path):
    count = 0
    try:
        for event, elem in ET.iterparse(path, events=("end",)):
            if elem.tag == "{{{}}}wpt".format(GPX_NS):
                count += 1
            elem.clear()
    except ET.ParseError:
        return -1
    return count


def validate_visit_grid_parts(manifest_path, expected_cells):
    result = OrderedDict(
        [
            ("manifest_parse_ok", False),
            ("files_parse_ok", False),
            ("file_count", 0),
            ("waypoint_count", 0),
        ]
    )
    if not manifest_path or not os.path.exists(manifest_path):
        result["files_parse_ok"] = expected_cells == 0
        return result
    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return result
    result["manifest_parse_ok"] = True
    files = manifest.get("files", [])
    result["file_count"] = len(files)
    all_ok = True
    total = 0
    for item in files:
        path = item.get("path")
        count = count_gpx_waypoints_streaming(path) if path else -1
        if count < 0 or count != item.get("waypoints"):
            all_ok = False
        total += max(count, 0)
    result["files_parse_ok"] = all_ok
    result["waypoint_count"] = total
    return result


def validate_fog_of_world_parts(manifest_path, expected_cells):
    result = OrderedDict(
        [
            ("manifest_parse_ok", False),
            ("files_parse_ok", False),
            ("file_count", 0),
            ("source_cell_count", 0),
            ("track_point_count", 0),
            ("segment_count", 0),
        ]
    )
    if not manifest_path or not os.path.exists(manifest_path):
        result["files_parse_ok"] = expected_cells == 0
        return result
    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return result
    result["manifest_parse_ok"] = True
    files = manifest.get("files", [])
    result["file_count"] = len(files)
    all_ok = True
    source_total = 0
    track_total = 0
    segment_total = 0
    for item in files:
        path = item.get("path")
        count = count_gpx_trackpoints_streaming(path) if path else -1
        segment_count = count_gpx_tracksegments_streaming(path) if path else -1
        if count < 0 or count != item.get("track_points") or segment_count < 0 or segment_count != item.get("segment_count", segment_count):
            all_ok = False
        source_total += int(item.get("source_cells", 0))
        track_total += max(count, 0)
        segment_total += max(segment_count, 0)
    result["files_parse_ok"] = all_ok
    result["source_cell_count"] = source_total
    result["track_point_count"] = track_total
    result["segment_count"] = segment_total
    return result


def validate_fog_of_world_story_parts(manifest_path, expected_story_points):
    result = OrderedDict(
        [
            ("manifest_parse_ok", False),
            ("files_parse_ok", False),
            ("file_count", 0),
            ("source_point_count", 0),
            ("track_point_count", 0),
            ("segment_count", 0),
        ]
    )
    if not manifest_path or not os.path.exists(manifest_path):
        result["files_parse_ok"] = expected_story_points == 0
        return result
    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return result
    result["manifest_parse_ok"] = True
    files = manifest.get("files", [])
    result["file_count"] = len(files)
    all_ok = True
    source_total = 0
    track_total = 0
    segment_total = 0
    for item in files:
        path = item.get("path")
        point_count = count_gpx_trackpoints_streaming(path) if path else -1
        segment_count = count_gpx_tracksegments_streaming(path) if path else -1
        if point_count < 0 or point_count != item.get("track_points") or segment_count < 0 or segment_count != item.get("segment_count"):
            all_ok = False
        source_total += int(item.get("source_points", 0))
        track_total += max(point_count, 0)
        segment_total += max(segment_count, 0)
    result["files_parse_ok"] = all_ok
    result["source_point_count"] = source_total
    result["track_point_count"] = track_total
    result["segment_count"] = segment_total
    return result


def count_gpx_trackpoints_streaming(path):
    count = 0
    try:
        for event, elem in ET.iterparse(path, events=("end",)):
            if elem.tag == "{{{}}}trkpt".format(GPX_NS):
                count += 1
            elem.clear()
    except ET.ParseError:
        return -1
    return count


def count_gpx_tracksegments_streaming(path):
    count = 0
    try:
        for event, elem in ET.iterparse(path, events=("end",)):
            if elem.tag == "{{{}}}trkseg".format(GPX_NS):
                count += 1
            elem.clear()
    except ET.ParseError:
        return -1
    return count


def visit_grid_coordinates_in_range(summary):
    if summary.get("tile_visit_cells", 0) == 0:
        return True
    lat_min = summary.get("tile_lat_min")
    lat_max = summary.get("tile_lat_max")
    lon_min = summary.get("tile_lon_min")
    lon_max = summary.get("tile_lon_max")
    if None in (lat_min, lat_max, lon_min, lon_max):
        return False
    return -90 <= float(lat_min) <= 90 and -90 <= float(lat_max) <= 90 and -180 <= float(lon_min) <= 180 and -180 <= float(lon_max) <= 180


def write_summary_json(summary):
    path = summary["outputs"]["summary_json"]
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2, ensure_ascii=False)


def write_report(summary):
    path = summary["outputs"]["report"]
    validation = summary.get("validation", {})
    lines = []
    lines.append("# OysterX Backup Conversion Report")
    lines.append("")
    lines.append("Generated: {}".format(utc_display(int(dt.datetime.now(tz=dt.timezone.utc).timestamp()))))
    lines.append("")
    lines.append("## Source Structure")
    lines.append("")
    for name, info in summary["source_files"].items():
        lines.append("- `{}`: {}, {} bytes, SHA-256 `{}`".format(name, info["kind"], info["size_bytes"], info["sha256"]))
    lines.append("")
    lines.append("`OXDB_user` is the user database. `OXDB_world` stores offline map tile/cache/index tables. `memory` is a Zip archive. `tiles` is a concatenation of 10-byte headers plus zlib-compressed SQLite databases; these nested databases contain high-density visit-grid data.")
    lines.append("")
    lines.append("## User Tables")
    lines.append("")
    for table, count in summary["user_table_counts"].items():
        lines.append("- `{}`: {} rows".format(table, count))
    lines.append("")
    lines.append("## Reconstructed Data Model")
    lines.append("")
    lines.append("- `OXStory`: primary timeline/location table. Grain is one point per unique Unix-second `Time`. Fields: `latitude`/`longitude` in decimal degrees, `CityIndex` foreign-key-like reference to `OXCity.CityIdx`, and `Status` enum observed as `{}`. Confidence: high.".format(format_mapping(summary["story_status_counts"])))
    lines.append("- `OXTimeLinePoint`: timeline marker table keyed by `Time`; both markers in this backup join to `OXStory` and are exported as GPX waypoints. Confidence: medium-high.")
    lines.append("- `OXCity`: city/province/country and app-specific aggregate fields. `Stay` appears to be accumulated stay duration in seconds for important rows; `Area`, `LandMark`, `PostCard`, and `BoughtLandmark` are app-specific progress/stat fields. Confidence: medium.")
    lines.append("- `OXLandmark`: purchased/earned landmark records with `Suitable_City`, resource path, Unix-second `Date`, and receipt text. Confidence: medium.")
    lines.append("- `tiles`: 4-letter stream key encodes the high 16 bits of a 32-bit Morton/Z-order Web Mercator z16 tile id; nested `OXDB_Tile.TileIdx` stores the low 16 bits; each 512-byte `TileData` is a 64x64 LSB bitset of visited subcells. Confidence: high, calibrated against `OXDB_world.OXDB_TileGeo` and `OXStory` hits.")
    lines.append("- `OXTrip`, `OXTripNode`, `OXPhoto`, `OXLive`: schema present but empty in this backup, so no trip routes, trip nodes, photo geotags, or live entries could be exported from those tables.")
    lines.append("- Altitude, speed, heading, horizontal accuracy, and timezone fields are not present in the user tables inspected.")
    lines.append("")
    lines.append("## Converted Content")
    lines.append("")
    lines.append("- GPX track points from `OXStory`: {}".format(summary["gpx_track_points"]))
    lines.append("- GPX waypoints from `OXTimeLinePoint` joined to `OXStory`: {}".format(summary["gpx_waypoints"]))
    lines.append("- Dense visit-grid cells decoded from `tiles`: {} cells across {} nested SQLite streams and {} tile records".format(summary.get("tile_visit_cells", 0), summary.get("tile_streams", 0), summary.get("tile_records", 0)))
    parts = summary.get("visit_grid_gpx_parts", {})
    if parts.get("file_count"):
        lines.append(
            "- Generic waypoint split GPX files: {} files, {} total waypoints, max {} waypoints per file".format(
                parts.get("file_count"),
                parts.get("total_waypoints"),
                parts.get("max_waypoints_per_file"),
            )
        )
    fog_parts = summary.get("fog_of_world_gpx", {})
    if fog_parts.get("file_count"):
        lines.append(
            "- Fog of World track GPX files: {} files, {} source cells, {} GPX track points, {} synthetic track points, mode `{}`".format(
                fog_parts.get("file_count"),
                fog_parts.get("total_source_cells"),
                fog_parts.get("total_track_points"),
                fog_parts.get("synthetic_track_points"),
                fog_parts.get("track_mode"),
            )
        )
    story_parts = summary.get("fog_of_world_story_gpx", {})
    if story_parts.get("file_count"):
        lines.append(
            "- Fog of World chronological OXStory GPX files: {} files, {} source GPS points, {} track segments, {} GPX track points".format(
                story_parts.get("file_count"),
                story_parts.get("source_points"),
                story_parts.get("segment_count"),
                story_parts.get("track_points"),
            )
        )
    lines.append("- Preservation XML rows from all `OXDB_user` tables: included")
    lines.append("- Extracted media files from `memory`: {}".format(len(summary["extracted_media"])))
    lines.append("- Time range: {} to {}".format(summary["time_min_utc"], summary["time_max_utc"]))
    if summary.get("tile_time_min") is not None:
        lines.append("- Visit-grid tile timestamp range: {} to {}".format(utc_display(summary.get("tile_time_min")), utc_display(summary.get("tile_time_max"))))
        lines.append("- Visit-grid coordinate range: lat {}..{}, lon {}..{}".format(summary.get("tile_lat_min"), summary.get("tile_lat_max"), summary.get("tile_lon_min"), summary.get("tile_lon_max")))
    lines.append("")
    lines.append("## Validation")
    lines.append("")
    for key, value in validation.items():
        lines.append("- `{}`: `{}`".format(key, value))
    lines.append("- `story_points_without_city_match`: `{}`".format(summary["story_points_without_city_match"]))
    lines.append("")
    lines.append("## Unconfirmed or Unconverted Fields")
    lines.append("")
    lines.append("- `Status`, `PointType`, `LandMark`, `PostCard`, `Area`, and `BoughtLandmark` are preserved but their exact OysterX UI meanings are not fully documented.")
    lines.append("- Visit-grid cells from `tiles` are exported as GPX waypoints and XML tiles. Their timestamp is tile-record level metadata, not a proven per-subcell GPS fix time, so they are not merged into the ordered `OXStory` track.")
    lines.append("- `OXDB_world` tile BLOB rows are retained in preservation XML as map/index context; user-migratable high-density cells are decoded from the top-level `tiles` archive.")
    lines.append("- No photo-location associations were present in `OXPhoto`; the profile image in `memory` is extracted and listed in XML but not geotagged.")
    lines.append("- Independent reverse-engineering check is available at `analysis/deep_tiles_analysis.py`; its JSON output is `analysis/deep_tiles_analysis.json`.")
    lines.append("")
    lines.append("## Output Files")
    lines.append("")
    for label, output_path in summary["outputs"].items():
        lines.append("- `{}`: `{}`".format(label, output_path))
    if parts.get("file_count"):
        lines.append("")
        lines.append("Waypoint split GPX files are listed in `{}`. They are normal GPX 1.1 waypoint files for apps that accept dense waypoint imports.".format(summary["outputs"].get("visit_grid_gpx_parts_manifest")))
    if fog_parts.get("file_count"):
        lines.append("")
        lines.append("Fog of World import order: import the GPX track files listed in `{}`. These files use GPX `trk/trkseg/trkpt` records because Fog of World documents GPX/KML import as track import. In `cell-segments` mode each source visit-grid cell is an independent tiny segment, so the converter does not invent connections between cells.".format(summary["outputs"].get("fog_of_world_gpx_manifest")))
    if story_parts.get("file_count"):
        lines.append("")
        lines.append("Chronological Fog of World import option: import the GPX files listed in `{}` to use the original `OXStory.Time` point order. This avoids connecting dense visit-grid cells by tile/bit order. Segments are split when time gaps exceed {} seconds or distance gaps exceed {} meters.".format(
            summary["outputs"].get("fog_of_world_story_gpx_manifest"),
            story_parts.get("split_max_gap_seconds"),
            story_parts.get("split_max_distance_meters"),
        ))
    for media in summary["extracted_media"]:
        lines.append("- extracted media: `{}` from `{}`".format(media["output_path"], media["archive_path"]))
    lines.append("")
    lines.append("## Run Again")
    lines.append("")
    lines.append("```bash")
    lines.append("python3 convert_oysterx.py --source . --output converted")
    lines.append("python3 convert_oysterx.py --source . --output converted --visit-grid-gpx-mode split --visit-grid-points-per-file 50000")
    lines.append("python3 convert_oysterx.py --source . --output converted --visit-grid-gpx-mode split --visit-grid-points-per-file 50000 --fog-of-world --fog-of-world-points-per-file 50000")
    lines.append("python3 convert_oysterx.py --source . --output converted --visit-grid-gpx-mode split --visit-grid-points-per-file 50000 --fog-of-world --fog-of-world-track-mode cell-segments --fog-of-world-points-per-file 50000")
    lines.append("python3 convert_oysterx.py --source . --output converted --visit-grid-gpx-mode split --visit-grid-points-per-file 50000 --fog-of-world-story")
    lines.append("python3 convert_oysterx.py --source . --output converted --validate-only")
    lines.append("```")
    lines.append("")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("\n".join(lines))


def format_mapping(mapping):
    return "{" + ", ".join("{}: {}".format(key, value) for key, value in dict(mapping).items()) + "}"


def convert_workspace(
    source_dir,
    output_dir,
    validate_only=False,
    visit_grid_gpx_mode="single",
    visit_grid_points_per_file=DEFAULT_VISIT_GRID_POINTS_PER_FILE,
    fog_of_world=False,
    fog_of_world_points_per_file=DEFAULT_VISIT_GRID_POINTS_PER_FILE,
    fog_of_world_track_mode="tile-segments",
    fog_of_world_story=False,
    fog_of_world_story_points_per_file=DEFAULT_STORY_POINTS_PER_FILE,
    story_split_max_gap_seconds=DEFAULT_STORY_SPLIT_MAX_GAP_SECONDS,
    story_split_max_distance_meters=DEFAULT_STORY_SPLIT_MAX_DISTANCE_METERS,
):
    source_dir = os.path.abspath(source_dir)
    output_dir = os.path.abspath(output_dir)
    os.makedirs(output_dir, exist_ok=True)

    user_db_path = os.path.join(source_dir, "OXDB_user")
    if not os.path.exists(user_db_path):
        raise FileNotFoundError("Missing OXDB_user in {}".format(source_dir))

    inventory = detect_source_files(source_dir)
    if validate_only:
        summary = load_existing_summary_for_validation(source_dir, output_dir, inventory)
        validate_outputs(summary)
        print_validation(summary)
        return summary

    memory_entries = collect_zip_entries(os.path.join(source_dir, "memory"))
    extracted_media = extract_memory_media(source_dir, output_dir)

    user_conn = sqlite_readonly_connect(user_db_path)
    world_conn = None
    world_db_path = os.path.join(source_dir, "OXDB_world")
    if os.path.exists(world_db_path):
        world_conn = sqlite_readonly_connect(world_db_path)
    try:
        story_rows = fetch_all(user_conn, "OXStory", "Time")
        timeline_rows = fetch_all(user_conn, "OXTimeLinePoint", "Time")
        city_rows = fetch_all(user_conn, "OXCity", default_order_by("OXCity"))
        city_index = build_city_index(city_rows)

        summary = compute_summary(source_dir, output_dir, inventory, user_conn, world_conn, memory_entries, extracted_media)
        generate_gpx(story_rows, timeline_rows, city_index, summary["outputs"]["gpx"])
        generate_preservation_xml(source_dir, summary["outputs"]["xml"], inventory, user_conn, world_conn, memory_entries, extracted_media)
        visit_stats = generate_visit_grid_exports(
            source_dir,
            output_dir,
            gpx_mode=visit_grid_gpx_mode,
            points_per_file=visit_grid_points_per_file,
            fog_of_world=fog_of_world,
            fog_points_per_file=fog_of_world_points_per_file,
            fog_track_mode=fog_of_world_track_mode,
        )
        summary.update(visit_stats)
        summary["fog_of_world_story_enabled"] = bool(fog_of_world_story)
        if fog_of_world_story:
            summary.update(
                generate_fog_of_world_story_exports(
                    story_rows,
                    output_dir,
                    points_per_file=fog_of_world_story_points_per_file,
                    max_gap_seconds=story_split_max_gap_seconds,
                    max_distance_meters=story_split_max_distance_meters,
                )
            )
        validate_outputs(summary)
        write_summary_json(summary)
        write_report(summary)
        if validate_only:
            print_validation(summary)
        return summary
    finally:
        user_conn.close()
        if world_conn:
            world_conn.close()


def load_existing_summary_for_validation(source_dir, output_dir, inventory):
    summary_path = os.path.join(output_dir, "conversion_summary.json")
    if os.path.exists(summary_path):
        with open(summary_path, "r", encoding="utf-8") as handle:
            summary = json.load(handle, object_pairs_hook=OrderedDict)
    else:
        user_conn = sqlite_readonly_connect(os.path.join(source_dir, "OXDB_user"))
        world_conn = None
        world_db_path = os.path.join(source_dir, "OXDB_world")
        if os.path.exists(world_db_path):
            world_conn = sqlite_readonly_connect(world_db_path)
        try:
            summary = compute_summary(source_dir, output_dir, inventory, user_conn, world_conn, collect_zip_entries(os.path.join(source_dir, "memory")), [])
        finally:
            user_conn.close()
            if world_conn:
                world_conn.close()
    summary["source_dir"] = os.path.abspath(source_dir)
    summary["output_dir"] = os.path.abspath(output_dir)
    summary["source_files"] = inventory
    if "outputs" not in summary:
        summary["outputs"] = OrderedDict()
    summary["outputs"].update(
        OrderedDict(
            [
                ("gpx", os.path.abspath(os.path.join(output_dir, "oysterx_export.gpx"))),
                ("visit_grid_gpx", os.path.abspath(os.path.join(output_dir, "oysterx_visit_grid.gpx"))),
                ("visit_grid_gpx_parts_dir", os.path.abspath(os.path.join(output_dir, "oysterx_visit_grid_parts"))),
                (
                    "visit_grid_gpx_parts_manifest",
                    os.path.abspath(os.path.join(output_dir, "oysterx_visit_grid_parts", "manifest.json")),
                ),
                ("fog_of_world_gpx_dir", os.path.abspath(os.path.join(output_dir, "oysterx_fog_of_world_gpx"))),
                (
                    "fog_of_world_gpx_manifest",
                    os.path.abspath(os.path.join(output_dir, "oysterx_fog_of_world_gpx", "manifest.json")),
                ),
                ("fog_of_world_story_gpx_dir", os.path.abspath(os.path.join(output_dir, "oysterx_fog_of_world_story_gpx"))),
                (
                    "fog_of_world_story_gpx_manifest",
                    os.path.abspath(os.path.join(output_dir, "oysterx_fog_of_world_story_gpx", "manifest.json")),
                ),
                ("xml", os.path.abspath(os.path.join(output_dir, "oysterx_full.xml"))),
                ("visit_grid_xml", os.path.abspath(os.path.join(output_dir, "oysterx_visit_grid.xml"))),
                ("report", os.path.abspath(os.path.join(output_dir, "conversion_report.md"))),
                ("summary_json", os.path.abspath(summary_path)),
            ]
        )
    )
    return summary


def print_validation(summary):
    for key, value in summary.get("validation", {}).items():
        print("{}={}".format(key, value))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Convert OysterX backup files to GPX and preservation XML.")
    parser.add_argument("--source", default=".", help="Directory containing OXDB_user/OXDB_world/memory/tiles")
    parser.add_argument("--output", default="converted", help="Output directory")
    parser.add_argument("--validate-only", action="store_true", help="Run conversion and print validation summary")
    parser.add_argument(
        "--visit-grid-gpx-mode",
        choices=sorted(VISIT_GRID_GPX_MODES),
        default="single",
        help="Write dense visit-grid GPX as one file, split files, or both",
    )
    parser.add_argument(
        "--visit-grid-points-per-file",
        type=int,
        default=DEFAULT_VISIT_GRID_POINTS_PER_FILE,
        help="Maximum visit-grid waypoints per split GPX file",
    )
    parser.add_argument(
        "--fog-of-world",
        action="store_true",
        help="Also write Fog of World-oriented split GPX track files from the dense visit grid",
    )
    parser.add_argument(
        "--fog-of-world-points-per-file",
        type=int,
        default=DEFAULT_VISIT_GRID_POINTS_PER_FILE,
        help="Maximum source visit-grid cells per Fog of World GPX part",
    )
    parser.add_argument(
        "--fog-of-world-track-mode",
        choices=sorted(FOG_OF_WORLD_TRACK_MODES),
        default="tile-segments",
        help="How dense visit-grid cells are represented as Fog of World GPX tracks",
    )
    parser.add_argument(
        "--fog-of-world-story",
        action="store_true",
        help="Also write Fog of World GPX tracks using original OXStory chronological point order",
    )
    parser.add_argument(
        "--fog-of-world-story-points-per-file",
        type=int,
        default=DEFAULT_STORY_POINTS_PER_FILE,
        help="Maximum OXStory source points per chronological Fog of World GPX part",
    )
    parser.add_argument(
        "--story-split-max-gap-seconds",
        type=int,
        default=DEFAULT_STORY_SPLIT_MAX_GAP_SECONDS,
        help="Start a new OXStory track segment after this time gap",
    )
    parser.add_argument(
        "--story-split-max-distance-meters",
        type=float,
        default=DEFAULT_STORY_SPLIT_MAX_DISTANCE_METERS,
        help="Start a new OXStory track segment after this distance gap",
    )
    args = parser.parse_args(argv)
    summary = convert_workspace(
        args.source,
        args.output,
        validate_only=args.validate_only,
        visit_grid_gpx_mode=args.visit_grid_gpx_mode,
        visit_grid_points_per_file=args.visit_grid_points_per_file,
        fog_of_world=args.fog_of_world,
        fog_of_world_points_per_file=args.fog_of_world_points_per_file,
        fog_of_world_track_mode=args.fog_of_world_track_mode,
        fog_of_world_story=args.fog_of_world_story,
        fog_of_world_story_points_per_file=args.fog_of_world_story_points_per_file,
        story_split_max_gap_seconds=args.story_split_max_gap_seconds,
        story_split_max_distance_meters=args.story_split_max_distance_meters,
    )
    if summary.get("tile_stream_errors"):
        print(
            "Warning: failed to decode {} of {} tile streams. See {} for details.".format(
                summary["tile_stream_errors"], summary["tile_streams"], summary["outputs"]["visit_grid_xml"]
            ),
            file=sys.stderr,
        )
    print("GPX: {}".format(summary["outputs"]["gpx"]))
    if os.path.exists(summary["outputs"]["visit_grid_gpx"]):
        print("Visit grid GPX: {}".format(summary["outputs"]["visit_grid_gpx"]))
    else:
        print("Visit grid GPX: not written in {} mode".format(summary.get("visit_grid_gpx_mode")))
    print("Visit grid GPX parts: {}".format(summary["outputs"]["visit_grid_gpx_parts_dir"]))
    print("Fog of World GPX parts: {}".format(summary["outputs"]["fog_of_world_gpx_dir"]))
    print("Fog of World OXStory GPX parts: {}".format(summary["outputs"]["fog_of_world_story_gpx_dir"]))
    print("XML: {}".format(summary["outputs"]["xml"]))
    print("Visit grid XML: {}".format(summary["outputs"]["visit_grid_xml"]))
    print("Report: {}".format(summary["outputs"]["report"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
