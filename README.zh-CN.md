# OysterX Converter

[English](README.md)

OysterX Converter 是一个 Python 命令行工具，用于把 OysterX 地图记录 App 的备份文件转换成开放的 GPX 1.1 和 XML 格式。

这个工具最初用于从已经停止维护的 OysterX 迁移数据，并针对 Fog of World 导入做了专门优化。

本项目代码使用 Codex 编写。

## 功能

- 读取包含 `OXDB_user`、`OXDB_world`、`memory`、`tiles` 的 OysterX 备份目录。
- 将 `OXStory` 时间线位置导出为 GPX 轨迹点。
- 将原始 SQLite 行和 OysterX 私有字段保存在 XML 中。
- 解码 OysterX `tiles` 中的高密度访问网格。
- 生成适合 Fog of World 导入的拆分 GPX 文件。
- 使用 `--fog-of-world-track-mode cell-segments` 避免在人为连接访问格时形成大片错误连线。
- 大型访问网格导出采用流式写入，避免一次性加载多 GB GPX 文件。

## 安装

支持 Windows、macOS 和 Linux，需要 Python 3.9 或更高版本，无需安装第三方运行时依赖。

在 Windows 上，可以在仓库目录打开 PowerShell 或命令提示符，直接运行：

```powershell
py -3 convert_oysterx.py --source backup --output converted
```

如果系统没有 `py` 命令，可将 `py -3` 换成 `python`。下文的 `oysterx-convert` 也可以替换为 `py -3 convert_oysterx.py`。复制多行命令时，请去掉行末的 `\` 并合并成一行。

如果旧版在 Windows 上识别到了 SQLite 数据流，但报告中的 tile 记录数为 0，请更新后重新转换原始备份。`--validate-only` 只会校验已有输出。

在 macOS 或 Linux 上，从仓库目录安装：

```bash
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install --upgrade pip setuptools wheel
python3 -m pip install -e .
```

然后运行：

```bash
oysterx-convert --help
```

也可以不安装，直接运行脚本：

```bash
python3 convert_oysterx.py --help
```

## 快速开始

把 OysterX 备份文件放在同一个目录：

```text
backup/
  OXDB_user
  OXDB_world
  memory
  tiles
```

转换全部数据：

```bash
oysterx-convert --source backup --output converted
```

推荐的 Fog of World 高密度访问网格导出命令：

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

校验已有输出：

```bash
oysterx-convert --source backup --output converted --validate-only
```

## 输出文件

常见输出：

- `oysterx_export.gpx`：从 `OXDB_user.OXStory` 导出的 GPX 轨迹。
- `oysterx_full.xml`：保留 SQLite 原始行和私有字段的 XML。
- `oysterx_visit_grid.xml`：紧凑保存高密度 tile bitset 的 XML。
- `oysterx_visit_grid_parts/`：拆分后的 GPX waypoint 文件，适合支持密集 waypoint 导入的软件。
- `oysterx_fog_of_world_gpx/`：适合 Fog of World 的拆分 GPX track 文件。
- `conversion_summary.json`：机器可读的计数和校验结果。
- `conversion_report.md`：人类可读的转换报告。

导入 Fog of World 时，使用这个清单里列出的 GPX 文件：

```text
converted/oysterx_fog_of_world_gpx/manifest.json
```

## Fog of World 说明

OysterX `tiles` 里的高密度数据保存的是访问过的网格，而不是按顺序记录的 GPS 点。备份中没有每个访问格之间的原始连接关系，因此转换器不能恢复不存在的 per-cell 路径顺序。

推荐使用：

```bash
--fog-of-world-track-mode cell-segments
```

这个模式会把每个访问格写成一个独立的极短 GPX track segment。它保留所有解码出来的访问格，同时避免在相邻访问格之间制造假的连线。

更多说明见 [docs/fog-of-world.md](docs/fog-of-world.md)。

## 数据格式说明

逆向分析出的格式记录在 [docs/format.md](docs/format.md)。

概要：

- `OXDB_user` 是 SQLite 数据库，包含时间线、城市、地标、个人资料、行程和照片表。
- `memory` 是 ZIP 归档，通常保存媒体资源。
- `tiles` 是多个 zlib 压缩 SQLite 流的拼接文件。
- 嵌套的 `tiles` 流中包含 `OXDB_Tile(TileIdx, TileData, Timestamp)`。
- `TileData` 是 z16 Web Mercator tile 内部的 64x64 bitset，共 512 字节。

## 致谢

感谢 **Lydy Azure** 发现并报告 Windows 上的临时文件锁冲突，提出了优先在内存中读取 SQLite 数据库、必要时先关闭临时文件再交给 SQLite 打开的解决方法。

## 许可证

本项目使用 GPL-3.0-or-later，详见 [LICENSE](LICENSE)。
