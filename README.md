# OysterX Converter

[简体中文](README.zh-CN.md)

OysterX Converter is a Python CLI for converting OysterX map-record backup files into open GPX 1.1 and XML files.

It was built for migrating data out of the discontinued OysterX app, with special handling for Fog of World imports.

The project code was written with Codex.

## Features

- Reads OysterX backup workspaces containing `OXDB_user`, `OXDB_world`, `memory`, and `tiles`.
- Exports `OXStory` timeline points to GPX track points.
- Preserves original database rows and app-specific fields in XML.
- Decodes the dense OysterX `tiles` visit grid into GPX/XML.
- Writes Fog of World friendly split GPX files.
- Avoids artificial dense-cell connections with `--fog-of-world-track-mode cell-segments`.
- Streams large visit-grid exports instead of loading multi-gigabyte GPX files into memory.

## Install

From a cloned repository:

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip setuptools wheel
python3 -m pip install -e .
```

Then run:

```bash
oysterx-convert --help
```

You can also run the script directly without installing:

```bash
python3 convert_oysterx.py --help
```

## Quick Start

Place your OysterX backup files in one directory:

```text
backup/
  OXDB_user
  OXDB_world
  memory
  tiles
```

Convert everything:

```bash
oysterx-convert --source backup --output converted
```

Recommended Fog of World dense-grid export:

```bash
oysterx-convert \
  --source backup \
  --output converted \
  --visit-grid-gpx-mode split \
  --visit-grid-points-per-file 50000 \
  --fog-of-world \
  --fog-of-world-track-mode cell-segments \
  --fog-of-world-points-per-file 50000
```

Validate existing outputs:

```bash
oysterx-convert --source backup --output converted --validate-only
```

## Outputs

Typical output files:

- `oysterx_export.gpx`: GPX track from `OXDB_user.OXStory`.
- `oysterx_full.xml`: preservation XML with raw SQLite rows and original fields.
- `oysterx_visit_grid.xml`: compact XML preservation of dense tile bitsets.
- `oysterx_visit_grid_parts/`: split GPX waypoint files for apps that accept dense waypoint imports.
- `oysterx_fog_of_world_gpx/`: split GPX track files for Fog of World.
- `conversion_summary.json`: machine-readable counts and validation checks.
- `conversion_report.md`: human-readable report.

For Fog of World, import the GPX files listed in:

```text
converted/oysterx_fog_of_world_gpx/manifest.json
```

## Fog of World Notes

The dense OysterX `tiles` data stores visited grid cells, not ordered GPS fixes. The converter cannot recover a per-cell route order that is not present in the backup.

Use:

```bash
--fog-of-world-track-mode cell-segments
```

This writes each visited dense cell as an independent tiny GPX track segment. It keeps all decoded cells while avoiding fake lines between neighboring cells.

See [docs/fog-of-world.md](docs/fog-of-world.md) for details.

## Data Model Notes

The reverse-engineered format is documented in [docs/format.md](docs/format.md).

High-level summary:

- `OXDB_user` is a SQLite database containing user timeline, city, landmark, profile, trip, and photo tables.
- `memory` is a ZIP archive for media.
- `tiles` is a concatenation of zlib-compressed SQLite streams.
- Nested `tiles` streams contain `OXDB_Tile(TileIdx, TileData, Timestamp)`.
- `TileData` is a 512-byte 64x64 bitset inside a z16 Web Mercator tile.

## License

This project is licensed under GPL-3.0-or-later. See [LICENSE](LICENSE).
