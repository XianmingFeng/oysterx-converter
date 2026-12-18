import io
import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
import zlib
import xml.etree.ElementTree as ET
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path

import convert_oysterx


GPX_NS = {"gpx": "http://www.topografix.com/GPX/1/1", "ox": "https://oysterx.app/export"}
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def create_fixture_workspace(root):
    db_path = os.path.join(root, "OXDB_user")
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE OXCity (
            CityIdx INTEGER,
            Province TEXT,
            CountryIdx INTEGER,
            LandMark INTEGER DEFAULT 0,
            PostCard INTEGER DEFAULT 0,
            Stay INTEGER DEFAULT 0,
            Area INTEGER DEFAULT 0,
            BoughtLandmark TEXT,
            PRIMARY KEY(CityIdx, Province, CountryIdx)
        );
        CREATE TABLE OXStory (
            Time INTEGER NOT NULL UNIQUE,
            latitude REAL,
            longitude REAL,
            CityIndex INTEGER,
            Status INTEGER,
            PRIMARY KEY(Time)
        );
        CREATE TABLE OXTimeLinePoint (
            Time INTEGER NOT NULL UNIQUE,
            PointType INTEGER,
            Status INTEGER,
            PRIMARY KEY(Time)
        );
        CREATE TABLE OXLandmark (ID INT, Suitable_City INT, Picture_URL TEXT, Date INT, Receipt TEXT);
        CREATE TABLE OXPhoto (
            PhotoIdx TEXT NOT NULL UNIQUE,
            Address TEXT,
            Description TEXT,
            Location INTEGER,
            latitude REAL,
            longitude REAL,
            PRIMARY KEY(PhotoIdx)
        );
        CREATE TABLE OXProfile (
            Firebase_UID TEXT NOT NULL UNIQUE,
            Facebook_UID TEXT,
            Account TEXT,
            FirstName TEXT,
            LastName TEXT,
            Birthday INTEGER,
            Expiration INTEGER,
            PRIMARY KEY(Firebase_UID)
        );
        CREATE TABLE OXTrip (
            TripIdx INTEGER NOT NULL UNIQUE,
            TripName TEXT,
            TripNodes TEXT,
            StartTime INTEGER,
            EndTime INTEGER,
            Status INTEGER,
            CoverPhoto TEXT,
            Distant INTEGER,
            NumCity INTEGER,
            NumCountry INTEGER,
            LastEditTime INTEGER,
            PRIMARY KEY(TripIdx)
        );
        CREATE TABLE OXTripNode (
            TripNodeIdx INTEGER NOT NULL UNIQUE,
            NodeName TEXT,
            Time INTEGER,
            latitude REAL,
            longitude REAL,
            CityIndex INTEGER,
            PreviousTransportation INTEGER,
            PreviousTrack TEXT,
            Photos TEXT,
            Status INTEGER,
            Note TEXT,
            PostIdx TEXT,
            TimeDepart INTEGER,
            PRIMARY KEY(TripNodeIdx)
        );
        CREATE TABLE OXDBSetting (
            SettingID INTEGER NOT NULL,
            SettingName TEXT,
            SettingValue TEXT,
            PRIMARY KEY(SettingID)
        );
        """
    )
    conn.executemany(
        "INSERT INTO OXCity VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (101, "Fixture Province", 95, 3, 0, 123, 456, "1,"),
        ],
    )
    conn.executemany(
        "INSERT INTO OXStory VALUES (?, ?, ?, ?, ?)",
        [
            (1700000000, 22.5, 113.9, 101, 1),
            (1700000600, 22.6, 114.0, 999, 0),
        ],
    )
    conn.execute("INSERT INTO OXTimeLinePoint VALUES (?, ?, ?)", (1700000000, 1, 0))
    conn.execute("INSERT INTO OXLandmark VALUES (?, ?, ?, ?, ?)", (2, 101, "GlobeSprite/OXLandmark/house", 1700000000, "Yes!"))
    conn.execute("INSERT INTO OXProfile VALUES (?, ?, ?, ?, ?, ?, ?)", ("firebase-uid", None, "acct@example.invalid", "Ada", "Lovelace", 0, 0))
    conn.execute("INSERT INTO OXDBSetting VALUES (?, ?, ?)", (0, "DatabaseVersion", "8"))
    conn.commit()
    conn.close()

    world_path = os.path.join(root, "OXDB_world")
    world = sqlite3.connect(world_path)
    world.execute("CREATE TABLE OXDB_Tile_Z4 (TileIdx INT NOT NULL, TileData BLOB, Timestamp INT, PRIMARY KEY (TileIdx))")
    world.execute("INSERT INTO OXDB_Tile_Z4 VALUES (?, ?, ?)", (1, b'tile-bytes', 1700000000))
    world.commit()
    world.close()

    with zipfile.ZipFile(os.path.join(root, "memory"), "w") as archive:
        archive.writestr("Photos/OXProfile/ProfilePic.jpg", b"fake-jpeg")

    with open(os.path.join(root, "tiles"), "wb") as handle:
        handle.write(b"\x01\x04aadn\x00\x00\x00\x00")


def morton_encode(x, y):
    value = 0
    for bit in range(16):
        value |= ((x >> bit) & 1) << (2 * bit)
        value |= ((y >> bit) & 1) << (2 * bit + 1)
    return value


def stream_key_for_high16(high16):
    nibbles = [(high16 >> shift) & 0xF for shift in (0, 4, 8, 12)]
    return "".join(chr(ord("a") + nibble) for nibble in nibbles)


def create_tile_stream(high16, low16, bit_positions, timestamp):
    return create_tile_stream_rows(high16, [(low16, bit_positions, timestamp)])


def create_tile_stream_rows(high16, rows, *, wal=False):
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "tiles.sqlite"
        with closing(sqlite3.connect(path)) as conn:
            if wal:
                conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE OXDB_Tile (
                    TileIdx INTEGER NOT NULL UNIQUE,
                    TileData BLOB,
                    Timestamp INTEGER
                )
                """
            )
            for low16, bit_positions, timestamp in rows:
                data = bytearray(512)
                for pos in bit_positions:
                    data[pos // 8] |= 1 << (pos % 8)
                conn.execute("INSERT INTO OXDB_Tile VALUES (?, ?, ?)", (low16, bytes(data), timestamp))
            conn.commit()
        raw = path.read_bytes()
    compressed = zlib.compress(raw)
    return b"\x01\x04" + stream_key_for_high16(high16).encode("ascii") + len(compressed).to_bytes(4, "little") + compressed


def create_fixture_tiles_workspace(root):
    create_fixture_workspace(root)
    x = int((113.9 + 180) / 360 * 65536)
    lat = 22.5
    import math

    sin_lat = math.sin(math.radians(lat))
    y = int((0.5 - math.log((1 + sin_lat) / (1 - sin_lat)) / (4 * math.pi)) * 65536)
    combined = morton_encode(x, y)
    self_high = combined >> 16
    low16 = combined & 0xFFFF
    bit_pos_a = 10 * 64 + 11
    bit_pos_b = 10 * 64 + 12
    with open(os.path.join(root, "tiles"), "wb") as handle:
        handle.write(create_tile_stream(self_high, low16, [bit_pos_a, bit_pos_b], 1700000000))


def create_fixture_tiles_workspace_with_two_tile_records(root):
    create_fixture_workspace(root)
    x = int((113.9 + 180) / 360 * 65536)
    lat = 22.5
    import math

    sin_lat = math.sin(math.radians(lat))
    y = int((0.5 - math.log((1 + sin_lat) / (1 - sin_lat)) / (4 * math.pi)) * 65536)
    combined_a = morton_encode(x, y)
    combined_b = morton_encode(x + 1, y)
    self_high = combined_a >> 16
    assert self_high == combined_b >> 16
    with open(os.path.join(root, "tiles"), "wb") as handle:
        handle.write(
            create_tile_stream_rows(
                self_high,
                [
                    (combined_a & 0xFFFF, [10 * 64 + 11], 1700000000),
                    (combined_b & 0xFFFF, [10 * 64 + 12], 1700000600),
                ],
            )
        )


def create_fixture_story_jump_workspace(root):
    create_fixture_workspace(root)
    conn = sqlite3.connect(os.path.join(root, "OXDB_user"))
    conn.execute("DELETE FROM OXStory")
    conn.execute("DELETE FROM OXTimeLinePoint")
    rows = [
        (1700000000, 22.5000001, 113.9000001, 101, 1),
        (1700000060, 22.5001002, 113.9001002, 101, 1),
        (1700000120, 23.5000003, 114.9000003, 101, 1),
        (1700000180, 23.5001004, 114.9001004, 101, 1),
    ]
    conn.executemany("INSERT INTO OXStory VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()


class OysterXConverterTest(unittest.TestCase):
    def test_project_metadata_for_github_release(self):
        required_files = [
            "README.md",
            "README.zh-CN.md",
            "LICENSE",
            "pyproject.toml",
            "setup.py",
            "MANIFEST.in",
            ".gitignore",
            ".github/workflows/tests.yml",
            "docs/format.md",
            "docs/fog-of-world.md",
        ]
        for rel_path in required_files:
            self.assertTrue(os.path.exists(os.path.join(PROJECT_ROOT, rel_path)), rel_path)

        with open(os.path.join(PROJECT_ROOT, ".gitignore"), "r", encoding="utf-8") as handle:
            ignore_text = handle.read()
        for pattern in [
            "OXDB_user",
            "OXDB_world",
            "memory",
            "tiles",
            "converted/",
            "output/",
            "analysis/tiles_streams/",
            "analysis/tiles_decompressed.sqlite",
            "analysis/*.json",
            "analysis/*.md",
        ]:
            self.assertIn(pattern, ignore_text)

    def test_pyproject_exposes_installable_cli(self):
        with open(os.path.join(PROJECT_ROOT, "pyproject.toml"), "r", encoding="utf-8") as handle:
            text = handle.read()

        self.assertIn('name = "oysterx-converter"', text)
        self.assertIn('requires-python = ">=3.9"', text)
        self.assertIn('oysterx-convert = "convert_oysterx:main"', text)
        self.assertIn('py-modules = ["convert_oysterx"]', text)

    def test_exports_gpx_xml_and_validation_summary(self):
        with tempfile.TemporaryDirectory() as root:
            create_fixture_workspace(root)
            out_dir = os.path.join(root, "converted")

            summary = convert_oysterx.convert_workspace(root, out_dir)

            self.assertEqual(summary["story_points"], 2)
            self.assertEqual(summary["gpx_track_points"], 2)
            self.assertEqual(summary["gpx_waypoints"], 1)
            self.assertEqual(summary["invalid_coordinate_points"], 0)
            self.assertEqual(summary["story_points_without_city_match"], 1)

            gpx_root = ET.parse(os.path.join(out_dir, "oysterx_export.gpx")).getroot()
            trkpts = gpx_root.findall(".//gpx:trkpt", GPX_NS)
            wpts = gpx_root.findall(".//gpx:wpt", GPX_NS)
            self.assertEqual(len(trkpts), 2)
            self.assertEqual(len(wpts), 1)
            self.assertEqual(trkpts[0].findtext("gpx:time", namespaces=GPX_NS), "2023-11-14T22:13:20Z")
            self.assertEqual(trkpts[1].findtext("gpx:extensions/ox:status", namespaces=GPX_NS), "0")
            self.assertEqual(trkpts[1].findtext("gpx:extensions/ox:cityIndex", namespaces=GPX_NS), "999")

            xml_root = ET.parse(os.path.join(out_dir, "oysterx_full.xml")).getroot()
            story_table = xml_root.find("./userDatabase/table[@name='OXStory']")
            self.assertEqual(story_table.attrib["rows"], "2")
            self.assertIsNotNone(xml_root.find("./userDatabase/table[@name='OXTrip']"))
            world_tile_table = xml_root.find("./worldDatabase/table[@name='OXDB_Tile_Z4']")
            self.assertEqual(world_tile_table.attrib["rows"], "1")
            self.assertIsNotNone(world_tile_table.find("./rows/row"))
            self.assertIsNotNone(xml_root.find("./sourceFiles/file[@name='memory']/zipEntry[@path='Photos/OXProfile/ProfilePic.jpg']"))

            extracted = os.path.join(out_dir, "extracted_media", "Photos", "OXProfile", "ProfilePic.jpg")
            self.assertTrue(os.path.exists(extracted))

    def test_exports_dense_visit_grid_from_tiles_archive(self):
        with tempfile.TemporaryDirectory() as root:
            create_fixture_tiles_workspace(root)
            out_dir = os.path.join(root, "converted")

            summary = convert_oysterx.convert_workspace(root, out_dir)

            self.assertEqual(summary["tile_streams"], 1)
            self.assertEqual(summary["tile_stream_errors"], 0)
            self.assertEqual(summary["tile_records"], 1)
            self.assertEqual(summary["tile_visit_cells"], 2)
            self.assertTrue(os.path.exists(os.path.join(out_dir, "oysterx_visit_grid.gpx")))
            self.assertTrue(os.path.exists(os.path.join(out_dir, "oysterx_visit_grid.xml")))

            gpx_root = ET.parse(os.path.join(out_dir, "oysterx_visit_grid.gpx")).getroot()
            wpts = gpx_root.findall(".//gpx:wpt", GPX_NS)
            self.assertEqual(len(wpts), 2)
            self.assertEqual(wpts[0].findtext("gpx:extensions/ox:sourceTable", namespaces=GPX_NS), "tiles/OXDB_Tile")
            self.assertEqual(wpts[0].findtext("gpx:extensions/ox:subgridSize", namespaces=GPX_NS), "64")

            xml_root = ET.parse(os.path.join(out_dir, "oysterx_visit_grid.xml")).getroot()
            self.assertEqual(xml_root.attrib["visitCells"], "2")

    def test_decodes_wal_and_regular_tile_streams_in_one_backup(self):
        with tempfile.TemporaryDirectory() as root:
            create_fixture_tiles_workspace(root)
            with open(os.path.join(root, "tiles"), "ab") as handle:
                handle.write(create_tile_stream_rows(1, [(2, [0, 63, 4095], 1700000600)], wal=True))

            summary = convert_oysterx.convert_workspace(root, os.path.join(root, "converted"))

            self.assertEqual(summary["tile_streams"], 2)
            self.assertEqual(summary["tile_stream_errors"], 0)
            self.assertEqual(summary["tile_records"], 2)
            self.assertEqual(summary["tile_visit_cells"], 5)
            self.assertEqual(summary["validation"]["visit_grid_waypoint_count"], 5)

    def test_cli_reports_unreadable_tile_stream_and_exports_valid_stream(self):
        with tempfile.TemporaryDirectory() as root:
            create_fixture_tiles_workspace(root)
            tiles = Path(root) / "tiles"
            invalid = zlib.compress(b"SQLite format 3\x00" + bytes(100))
            tiles.write_bytes(b"\x01\x04aaaa" + len(invalid).to_bytes(4, "little") + invalid + tiles.read_bytes())
            output = Path(root) / "converted"
            with redirect_stderr(io.StringIO()) as errors, redirect_stdout(io.StringIO()):
                convert_oysterx.main(["--source", root, "--output", str(output)])

            self.assertIn("failed to decode 1 of 2 tile streams", errors.getvalue())
            summary = json.loads((output / "conversion_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["validation"]["tile_stream_errors"], 1)
            self.assertEqual(summary["tile_visit_cells"], 2)

    def test_validate_only_uses_existing_outputs_without_rewriting(self):
        with tempfile.TemporaryDirectory() as root:
            create_fixture_tiles_workspace(root)
            out_dir = os.path.join(root, "converted")
            convert_oysterx.convert_workspace(root, out_dir)
            gpx_path = os.path.join(out_dir, "oysterx_visit_grid.gpx")
            before_mtime = os.path.getmtime(gpx_path)

            summary = convert_oysterx.convert_workspace(root, out_dir, validate_only=True)

            self.assertEqual(summary["validation"]["visit_grid_waypoints_match_cells"], True)
            self.assertEqual(os.path.getmtime(gpx_path), before_mtime)

    def test_exports_visit_grid_gpx_parts_for_large_importers(self):
        with tempfile.TemporaryDirectory() as root:
            create_fixture_tiles_workspace(root)
            out_dir = os.path.join(root, "converted")

            summary = convert_oysterx.convert_workspace(
                root,
                out_dir,
                visit_grid_gpx_mode="split",
                visit_grid_points_per_file=1,
            )

            parts_dir = os.path.join(out_dir, "oysterx_visit_grid_parts")
            manifest_path = os.path.join(parts_dir, "manifest.json")
            self.assertFalse(os.path.exists(os.path.join(out_dir, "oysterx_visit_grid.gpx")))
            self.assertTrue(os.path.isdir(parts_dir))
            self.assertTrue(os.path.exists(manifest_path))
            self.assertEqual(summary["outputs"]["visit_grid_gpx_parts_dir"], os.path.abspath(parts_dir))
            self.assertEqual(summary["outputs"]["visit_grid_gpx_parts_manifest"], os.path.abspath(manifest_path))
            self.assertEqual(summary["visit_grid_gpx_parts"]["file_count"], 2)
            self.assertEqual(summary["visit_grid_gpx_parts"]["total_waypoints"], 2)
            self.assertEqual(summary["validation"]["visit_grid_split_waypoints_match_cells"], True)

            with open(manifest_path, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            self.assertEqual(manifest["max_waypoints_per_file"], 1)
            self.assertEqual(manifest["total_waypoints"], 2)
            self.assertEqual(len(manifest["files"]), 2)
            for part in manifest["files"]:
                self.assertLessEqual(part["waypoints"], 1)
                self.assertEqual(convert_oysterx.count_gpx_waypoints_streaming(part["path"]), part["waypoints"])

    def test_exports_fog_of_world_track_parts(self):
        with tempfile.TemporaryDirectory() as root:
            create_fixture_tiles_workspace_with_two_tile_records(root)
            out_dir = os.path.join(root, "converted")

            summary = convert_oysterx.convert_workspace(
                root,
                out_dir,
                visit_grid_gpx_mode="split",
                visit_grid_points_per_file=10,
                fog_of_world=True,
                fog_of_world_points_per_file=1,
            )

            parts_dir = os.path.join(out_dir, "oysterx_fog_of_world_gpx")
            manifest_path = os.path.join(parts_dir, "manifest.json")
            self.assertTrue(os.path.isdir(parts_dir))
            self.assertTrue(os.path.exists(manifest_path))
            self.assertEqual(summary["outputs"]["fog_of_world_gpx_dir"], os.path.abspath(parts_dir))
            self.assertEqual(summary["outputs"]["fog_of_world_gpx_manifest"], os.path.abspath(manifest_path))
            self.assertEqual(summary["fog_of_world_gpx"]["file_count"], 2)
            self.assertEqual(summary["fog_of_world_gpx"]["total_source_cells"], 2)
            self.assertEqual(summary["fog_of_world_gpx"]["total_track_points"], 4)
            self.assertEqual(summary["fog_of_world_gpx"]["synthetic_track_points"], 2)
            self.assertEqual(summary["validation"]["fog_of_world_source_cells_match"], True)
            self.assertEqual(summary["validation"]["fog_of_world_files_parse_ok"], True)

            with open(manifest_path, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            self.assertEqual(manifest["max_source_cells_per_file"], 1)
            self.assertEqual(len(manifest["files"]), 2)
            first_root = ET.parse(manifest["files"][0]["path"]).getroot()
            self.assertEqual(len(first_root.findall(".//gpx:wpt", GPX_NS)), 0)
            self.assertGreaterEqual(len(first_root.findall(".//gpx:trkpt", GPX_NS)), 2)

    def test_exports_fog_of_world_isolated_cell_segments_without_artificial_connections(self):
        with tempfile.TemporaryDirectory() as root:
            create_fixture_tiles_workspace(root)
            out_dir = os.path.join(root, "converted")

            summary = convert_oysterx.convert_workspace(
                root,
                out_dir,
                visit_grid_gpx_mode="split",
                visit_grid_points_per_file=10,
                fog_of_world=True,
                fog_of_world_points_per_file=10,
                fog_of_world_track_mode="cell-segments",
            )

            manifest_path = os.path.join(out_dir, "oysterx_fog_of_world_gpx", "manifest.json")
            with open(manifest_path, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            self.assertEqual(manifest["track_mode"], "cell-segments")
            self.assertEqual(manifest["total_source_cells"], 2)
            self.assertEqual(manifest["total_track_points"], 4)
            self.assertEqual(manifest["synthetic_track_points"], 2)
            self.assertEqual(manifest["segment_count"], 2)

            gpx_root = ET.parse(manifest["files"][0]["path"]).getroot()
            trksegs = gpx_root.findall(".//gpx:trkseg", GPX_NS)
            self.assertEqual(len(trksegs), 2)
            self.assertTrue(all(len(seg.findall("gpx:trkpt", GPX_NS)) == 2 for seg in trksegs))

    def test_exports_fog_of_world_story_tracks_with_original_time_order_and_gap_splits(self):
        with tempfile.TemporaryDirectory() as root:
            create_fixture_story_jump_workspace(root)
            out_dir = os.path.join(root, "converted")

            summary = convert_oysterx.convert_workspace(
                root,
                out_dir,
                visit_grid_gpx_mode="split",
                visit_grid_points_per_file=10,
                fog_of_world_story=True,
                story_split_max_distance_meters=5000,
                story_split_max_gap_seconds=3600,
            )

            parts_dir = os.path.join(out_dir, "oysterx_fog_of_world_story_gpx")
            manifest_path = os.path.join(parts_dir, "manifest.json")
            self.assertTrue(os.path.exists(manifest_path))
            self.assertEqual(summary["outputs"]["fog_of_world_story_gpx_dir"], os.path.abspath(parts_dir))
            self.assertEqual(summary["fog_of_world_story_gpx"]["source_points"], 4)
            self.assertEqual(summary["fog_of_world_story_gpx"]["segment_count"], 2)
            self.assertEqual(summary["fog_of_world_story_gpx"]["synthetic_track_points"], 0)
            self.assertEqual(summary["validation"]["fog_of_world_story_source_points_match"], True)
            self.assertEqual(summary["validation"]["fog_of_world_story_files_parse_ok"], True)

            with open(manifest_path, "r", encoding="utf-8") as handle:
                manifest = json.load(handle)
            gpx_root = ET.parse(manifest["files"][0]["path"]).getroot()
            trksegs = gpx_root.findall(".//gpx:trkseg", GPX_NS)
            self.assertEqual(len(trksegs), 2)
            self.assertEqual(len(gpx_root.findall(".//gpx:trkpt", GPX_NS)), 4)
            first_lat = trksegs[0].findall("gpx:trkpt", GPX_NS)[0].attrib["lat"]
            self.assertEqual(first_lat, "22.5000001")


if __name__ == "__main__":
    unittest.main()
