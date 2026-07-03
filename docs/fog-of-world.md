# Fog of World Export Guide

Fog of World can import GPX track files. OysterX Converter writes split GPX files to make large imports manageable.

## Recommended Command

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

Import the GPX files listed in:

```text
converted/oysterx_fog_of_world_gpx/manifest.json
```

## Track Modes

### `cell-segments`

Recommended for Fog of World.

Each dense OysterX visit-grid cell becomes an independent tiny GPX `trkseg`. This keeps every decoded visited cell while avoiding artificial lines between cells.

This mode intentionally creates one synthetic second point per source cell so that each cell can be represented as a tiny GPX track segment.

### `tile-segments`

Legacy/compact mode.

This groups all set cells inside a tile into one track segment. It produces smaller files, but it creates artificial lines between cells because the source bitset does not store a true per-cell order.

## Why Exact Dense-Cell Route Order Cannot Be Recovered

The dense OysterX `tiles` data stores visited grid cells as a bitset. It does not store predecessor/successor links, per-cell timestamps, route ids, direction, or speed. A single tile-record timestamp can correspond to many cells, so sorting by timestamp cannot recover an exact path.

The converter therefore offers two different exports:

- `oysterx_visit_grid_parts/`: verbose waypoint split files for audit or apps that accept dense waypoints.
- `oysterx_fog_of_world_gpx/`: Fog of World track files; recommended mode is `cell-segments`.

## Validation

Run:

```bash
oysterx-convert --source backup --output converted --validate-only
```

The summary should report:

- `fog_of_world_source_cells_match=True`
- `fog_of_world_files_parse_ok=True`
- `visit_grid_split_waypoints_match_cells=True` when waypoint split files were written

