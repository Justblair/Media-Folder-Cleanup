# Media Folder Cleanup

A Python utility for tidying up media libraries after files have been deleted by a media player.

When a media player (Plex, Kodi, etc.) deletes a video file it often leaves the parent folder behind, along with leftover files such as `.nfo`, `.jpg`, `.srt`, and `.nzb`. This tool scans a root media directory, identifies those orphaned folders, and optionally removes them.

It can also flatten a library: **Full Cleanup** moves every video out of its own folder into the root folder, so you can browse them all in one place, then removes the folders left behind.

---

## Features

- Two cleanups: **Media Cleanup** (remove folders with no video) and **Full Cleanup** (move videos up, then remove their folders)
- GUI mode with live-updating console output (tkinter)
- CLI mode for scripting or headless use
- Colour-coded results — green for folders with media, orange for orphaned folders
- Summary showing total size of remaining media and leftover junk
- Optional CSV export for sorting and analysing in Excel
- Cross-platform — works on Windows and Linux
- Safe by default — always confirms before deleting anything

---

## Screenshots

![Media Folder Cleanup GUI](https://raw.githubusercontent.com/Justblair/Media-Folder-Cleanup/main/screenshot.png)
---

## Requirements

- Python 3.10 or later
- No third-party packages required
- `tkinter` is included with most Python installations (GUI mode only)

---

## Installation

```bash
git clone https://github.com/Justblair/Media-Folder-Cleanup.git
cd media-cleanup
```

No virtual environment or `pip install` needed.

---

## Usage

### GUI mode

Run with no arguments to open the GUI:

```bash
python media_cleanup.py
```

1. Click **Browse…** and select your root media folder
2. Tick **Create CSV report** if you want a spreadsheet of the results
3. Tick **Keep subtitles** if you want Full Cleanup to move them with their videos
4. Click **Media Cleanup** or **Full Cleanup**
5. Full Cleanup only: review the list of moves, then choose whether to go ahead
6. Review the output — orphaned folders are highlighted in orange
7. When prompted, choose whether to delete the orphaned folders

### CLI mode

```bash
# Scan only (dry run)
python media_cleanup.py /path/to/media

# Scan and delete (asks for confirmation)
python media_cleanup.py /path/to/media --delete

# Full cleanup: list what would be moved (dry run)
python media_cleanup.py /path/to/media --full

# Full cleanup: move videos and delete folders (asks before each step)
python media_cleanup.py /path/to/media --full --delete
```

---

## Full Cleanup Rules

- Videos are moved from any depth into the root folder. **This includes TV series**, so don't use it on a folder where you want to keep seasons together.
- Subtitles are deleted with the folder unless you tick **Keep subtitles** (or add `--keep-subtitles`). When kept, they move with their video. Any that can't be matched to a video are listed and still deleted.
- Nothing is overwritten. If a name is taken, the folder's name is added: `film (Folder).mkv`.
- A lone video with a meaningless name, such as `movie.mkv` or a long random code, takes its folder's name.
- Small sample clips next to a bigger video are not moved, and are deleted with the folder.
- DVD and Blu-ray copies (`VIDEO_TS`, `BDMV`) are left as they are, because they only play as a set.
- Folders that can't be fully read are left alone, in both cleanups.
- Links and system folders, such as recycle bins, are ignored in both cleanups.

If Radarr, Sonarr or similar manages the library, it will not know the files have moved.

---

## CSV Export

When **Create CSV report** is ticked, a file is saved into the scanned folder:

```
media_cleanup_20260506_143022.csv
```

| Column | Description |
|---|---|
| Folder Name | Name of the subfolder |
| Status | `Has Media`, `No Media` or `Could Not Read` |
| Size (Bytes) | Raw byte count — sort by this column in Excel |
| Size (Readable) | Human-friendly size (KB, MB, GB) |
| Full Path | Absolute path to the folder |

---

## Supported Media Formats

`.mp4` `.avi` `.mkv` `.mov` `.wmv` `.m4v` `.ts` `.mpg` `.mpeg` `.flv` `.webm` `.divx` `.xvid` `.iso` `.vob` `.m2ts` `.rmvb` `.ogv` `.mts` `.3gp` `.m2v` `.asf` `.rm` `.f4v`

Additional extensions can be added to the `MEDIA_EXTENSIONS` set at the top of `media_cleanup.py`.

---

## Folder Structure Assumed

```
/media/
├── Film Title (Year)/
│   └── film.mkv
├── TV Show Name/
│   ├── Season 01/
│   │   └── episode.mp4
│   └── poster.jpg
└── Orphaned Show/          ← no video files remain
    ├── show.nfo
    └── poster.jpg
```

The tool scans immediate subfolders of the root. Each subfolder is checked recursively for any media file, so nested season folders are handled correctly.

---

## License

MIT
