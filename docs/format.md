# OysterX Backup Format Notes

These notes describe the OysterX backup structures currently handled by OysterX Converter.

## Top-Level Files

Known backup files:

- `OXDB_user`: SQLite database with user timeline/location records and app metadata.
- `OXDB_world`: SQLite database with map tile geography/cache tables.
- `memory`: ZIP archive, typically containing media resources.
- `tiles`: custom concatenation of zlib-compressed SQLite streams.

## User Database

Important `OXDB_user` tables:

- `OXStory`: timeline/location table keyed by Unix-second `Time`; includes `latitude`, `longitude`, `CityIndex`, and `Status`.
- `OXTimeLinePoint`: timeline markers keyed by `Time`; exported as GPX waypoints when they join to `OXStory`.
- `OXCity`: city/province/country metadata and app-specific progress fields.
- `OXLandmark`: landmark resource/date/receipt records.
- `OXTrip`, `OXTripNode`, `OXPhoto`, `OXLive`: optional trip, photo, and live-entry tables.

Unknown app-specific fields are preserved in XML and GPX extensions when possible.

## Dense Visit Grid

The top-level `tiles` file is parsed as repeated records:

```text
2 byte magic/header: 01 04
4 byte stream key: ASCII a..p
4 byte compressed length: little-endian uint32
N byte zlib stream: compressed SQLite database
```

Each nested SQLite stream contains:

```sql
CREATE TABLE "OXDB_Tile" (
  `TileIdx` INTEGER NOT NULL UNIQUE,
  `TileData` BLOB,
  `Timestamp` INTEGER
)
```

The 4-letter stream key encodes the high 16 bits of a 32-bit Morton/Z-order Web Mercator z16 tile id. `OXDB_Tile.TileIdx` stores the low 16 bits.

`TileData` is a 512-byte 64x64 LSB-first bitset. A set bit means a subcell inside that z16 tile was visited.

## Precision Limit

Dense visit-grid coordinates are exported as the center of each decoded subcell. This is the highest precision directly recoverable from the observed `tiles` bitset. The dense grid does not contain per-cell GPS accuracy, altitude, speed, heading, or ordered route relationships.

