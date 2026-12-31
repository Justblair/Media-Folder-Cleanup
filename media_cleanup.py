#!/usr/bin/env python3
"""
Media folder cleanup tool.

Two cleanups are available:

  Media cleanup  Finds subfolders that no longer contain any media files
                 (leftovers after a media player deletes the video) and offers
                 to delete them.
  Full cleanup   First moves every video out of its subfolder into the root
                 folder, then runs the media cleanup on what is left.

Run with no arguments for the GUI, or supply a path for CLI mode:
    python media_cleanup.py
    python media_cleanup.py /path/to/media
    python media_cleanup.py /path/to/media --delete
    python media_cleanup.py /path/to/media --full
    python media_cleanup.py /path/to/media --full --delete
"""

import argparse
import csv
import os
import queue
import re
import shutil
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

MEDIA_EXTENSIONS = {
    ".mp4", ".avi", ".mkv", ".mov", ".wmv", ".m4v",
    ".ts", ".mpg", ".mpeg", ".flv", ".webm", ".divx",
    ".xvid", ".iso", ".vob", ".m2ts", ".rmvb", ".ogv",
    ".mts", ".3gp", ".m2v", ".asf", ".rm", ".f4v",
}

SUBTITLE_EXTENSIONS = {".srt", ".sub", ".idx", ".ass", ".ssa", ".vtt", ".smi", ".sup"}

# A DVD or Blu-ray copy only plays if its files stay together, so full cleanup
# leaves these folders exactly as they are.
DISC_FOLDERS = {"video_ts", "bdmv"}
DISC_EXTENSIONS = {".vob", ".ifo", ".bup"}

# A video named "sample" is only treated as a sample if it is also this small.
SAMPLE_MAX_BYTES = 300 * 1024 * 1024
SAMPLE_WORD = re.compile(r"(?<![a-z0-9])sample(?![a-z0-9])", re.IGNORECASE)

# Names that say nothing about the film ("movie", "title00", long random codes).
# These are swapped for the folder's name, which would otherwise be lost.
MEANINGLESS_NAME = re.compile(
    r"(movie|film|video|feature|main|title[ _]?\d*|[a-f0-9]{16,}|(?=.*\d)[a-z0-9]{24,})",
    re.IGNORECASE,
)

# System and recycle bin folders that are never scanned.
SKIP_FOLDERS = {"system volume information", "#recycle", "lost+found"}

# Folder states
MEDIA, NO_MEDIA, UNREADABLE = "Has Media", "No Media", "Could Not Read"

Result = tuple[Path, str, int]  # folder, state, size in bytes

# ---------------------------------------------------------------------------
# Core logic (shared by CLI and GUI)
# ---------------------------------------------------------------------------

def is_link(path: Path) -> bool:
    is_junction = getattr(os.path, "isjunction", lambda _: False)  # Python 3.12+
    return path.is_symlink() or is_junction(path)


def list_subfolders(root: Path) -> list[Path]:
    """Folders to check, ignoring links and system/recycle bin folders."""
    return sorted(
        f for f in root.iterdir()
        if f.is_dir()
        and not is_link(f)
        and not f.name.startswith(("$", ".", "@"))
        and f.name.lower() not in SKIP_FOLDERS
    )


def list_files(folder: Path) -> list[Path]:
    """Every file under folder. Raises OSError if any part can't be read."""
    def fail(exc: OSError) -> None:
        raise exc

    files = []
    for current, dirs, names in os.walk(folder, onerror=fail):
        dirs.sort()
        files.extend(Path(current, name) for name in sorted(names))
    return files


def check_folder(folder: Path, ignore: frozenset[Path] = frozenset()) -> tuple[str, int]:
    """Return the folder's state and size.

    A folder that can't be fully read is reported as UNREADABLE, never as
    NO_MEDIA, so it is not offered for deletion. Files in `ignore` (samples)
    don't count as media.
    """
    try:
        files = list_files(folder)
    except OSError:
        return UNREADABLE, 0
    size = 0
    has_media = False
    for f in files:
        if f.suffix.lower() in MEDIA_EXTENSIONS and f not in ignore:
            has_media = True
        try:
            size += f.stat().st_size
        except OSError:
            pass
    return (MEDIA if has_media else NO_MEDIA), size


def result_line(folder: Path, state: str, size: int) -> tuple[str, str]:
    """Return the console line and its colour tag for one folder."""
    label, tag = {
        MEDIA: ("[ok]", "ok"),
        NO_MEDIA: ("[no media]", "nomedia"),
        UNREADABLE: ("[unreadable]", "error"),
    }[state]
    shown = human_size(size) if state != UNREADABLE else "skipped"
    return f"  {label:<13} {folder.name:<50}  {shown:>10}", tag


def summary_lines(results: list[Result]) -> list[tuple[str, str]]:
    def part(state: str) -> tuple[int, str]:
        sizes = [size for _, st, size in results if st == state]
        return len(sizes), human_size(sum(sizes))

    media, media_size = part(MEDIA)
    empty, empty_size = part(NO_MEDIA)
    unreadable, _ = part(UNREADABLE)
    lines = [
        ("=" * 65, "separator"),
        (f"  Folders checked       : {len(results)}", ""),
        (f"  Remaining media       : {media} folder(s)  —  {media_size}", "ok"),
        (f"  Folders with no media : {empty} folder(s)  —  {empty_size} leftover", "nomedia"),
    ]
    if unreadable:
        lines.append((f"  Could not be read     : {unreadable} folder(s)  —  will not be deleted", "error"))
    lines.append(("=" * 65, "separator"))
    return lines


def delete_folder(folder: Path, ignore: frozenset[Path] = frozenset()) -> None:
    """Delete a leftover folder, checking again first that it holds no media."""
    state, _ = check_folder(folder, ignore)
    if state != NO_MEDIA:
        raise OSError("it now contains media or can't be read, so it was left alone")
    shutil.rmtree(folder)


# ---------------------------------------------------------------------------
# Full cleanup: move videos up into the root folder
# ---------------------------------------------------------------------------

@dataclass
class Plan:
    moves: list[tuple[Path, Path]] = field(default_factory=list)  # source, destination
    videos: int = 0
    subtitles: int = 0
    renamed: int = 0        # name already taken
    titled: int = 0         # meaningless name swapped for the folder's name
    samples: set[Path] = field(default_factory=set)
    multi: list[Path] = field(default_factory=list)       # folders with several videos
    discs: list[Path] = field(default_factory=list)       # DVD/Blu-ray copies, left alone
    unreadable: list[Path] = field(default_factory=list)
    keep_subs: bool = False
    lost_subs: list[Path] = field(default_factory=list)   # subtitles that will not be moved


def full_cleanup_problem(root: Path) -> str | None:
    """Refuse folders where moving every video to the top would be a disaster."""
    root = root.resolve()
    home = Path.home().resolve()
    if root == home or root in home.parents:
        return (
            f"{root} contains your whole user folder.\n"
            "Full cleanup would pull every video out of every folder inside it. "
            "Please choose your media folder instead."
        )
    return None


def is_disc(folder: Path, files: list[Path]) -> bool:
    return any(
        f.suffix.lower() in DISC_EXTENSIONS
        or any(part.lower() in DISC_FOLDERS for part in f.relative_to(folder).parts[:-1])
        for f in files
    )


def find_samples(folder: Path, videos: list[Path]) -> set[Path]:
    """Small videos marked "sample" that sit alongside a bigger, real video."""
    sizes = {v: v.stat().st_size for v in videos}
    marked = {
        v for v in videos
        if sizes[v] <= SAMPLE_MAX_BYTES
        and (SAMPLE_WORD.search(v.stem)
             or any(p.lower() in ("sample", "samples") for p in v.relative_to(folder).parts[:-1]))
    }
    biggest = max((sizes[v] for v in videos if v not in marked), default=0)
    return {v for v in marked if sizes[v] < biggest}


def match_subtitles(videos: list[Path], subs: list[Path]) -> list[tuple[Path, Path, str]]:
    """Pair subtitles with videos as (subtitle, video, text to add to the video's name)."""
    pairs = []
    lone_name = len({s.stem.lower() for s in subs}) == 1
    # Longest names first, so "Film 2.srt" goes to "Film 2" and not to "Film".
    by_length = sorted(videos, key=lambda v: len(v.stem), reverse=True)
    for sub in subs:
        stem = sub.stem
        for video in by_length:
            rest = stem[len(video.stem):]
            if (stem.lower().startswith(video.stem.lower())
                    and (not rest or not rest[0].isalnum())
                    and (len(videos) == 1 or sub.parent == video.parent)):
                pairs.append((sub, video, rest))
                break
        else:
            if len(videos) == 1:
                pairs.append((sub, videos[0], "" if lone_name else f".{stem}"))
    return pairs


def plan_full_cleanup(root: Path, subfolders: list[Path], keep_subs: bool = False,
                      progress=lambda i, folder: None) -> Plan:
    """Work out every move without touching anything."""
    plan = Plan(keep_subs=keep_subs)
    taken = {p.name.lower() for p in root.iterdir()}

    def free(name: str) -> bool:
        return name.lower() not in taken

    for i, folder in enumerate(subfolders, 1):
        progress(i, folder)
        try:
            files = list_files(folder)
            if is_disc(folder, files):
                plan.discs.append(folder)
                continue
            videos = [f for f in files if f.suffix.lower() in MEDIA_EXTENSIONS]
            samples = find_samples(folder, videos)
        except OSError:
            plan.unreadable.append(folder)
            continue

        plan.samples |= samples
        videos = [v for v in videos if v not in samples]
        if not videos:
            continue
        if len(videos) > 1:
            plan.multi.append(folder)

        subs = [f for f in files if f.suffix.lower() in SUBTITLE_EXTENSIONS]
        pairs = match_subtitles(videos, subs) if keep_subs else []
        plan.lost_subs += sorted(set(subs) - {s for s, _, _ in pairs})

        for video in videos:
            own = [(s, rest) for s, v, rest in pairs if v == video]

            # Never overwrite: if the name is taken, add the folder's name, then a number.
            base = video.stem
            if len(videos) == 1 and MEANINGLESS_NAME.fullmatch(base):
                base = folder.name
                plan.titled += 1
            stem, n = base, 1
            while not all(free(name) for name in
                          [stem + video.suffix] + [stem + rest + s.suffix for s, rest in own]):
                n += 1
                if base == folder.name:
                    stem = f"{base} ({n})"
                elif n == 2:
                    stem = f"{base} ({video.parent.name})"
                else:
                    stem = f"{base} ({video.parent.name}) ({n - 1})"
            if stem != base:
                plan.renamed += 1

            plan.moves.append((video, root / (stem + video.suffix)))
            taken.add((stem + video.suffix).lower())
            plan.videos += 1
            for sub, rest in own:
                name = stem + rest + sub.suffix
                if not free(name):  # two subtitles would end up with the same name
                    k = 2
                    while not free(f"{stem}{rest}.{k}{sub.suffix}"):
                        k += 1
                    name = f"{stem}{rest}.{k}{sub.suffix}"
                plan.moves.append((sub, root / name))
                taken.add(name.lower())
                plan.subtitles += 1
    return plan


def plan_lines(plan: Plan, root: Path) -> list[tuple[str, str]]:
    lines = []
    for src, dst in plan.moves:
        lines.append((f"  [move]        {src.relative_to(root)}", "ok"))
        if src.name != dst.name:
            lines.append((f"                  as {dst.name}", "ok"))
    for f in sorted(plan.samples):
        lines.append((f"  [sample]      {f.relative_to(root)}  (left to be deleted)", "nomedia"))
    reason = "no clear match, left to be deleted" if plan.keep_subs else "left to be deleted"
    for f in plan.lost_subs:
        lines.append((f"  [subtitle]    {f.relative_to(root)}  ({reason})", "nomedia"))
    for f in plan.discs:
        lines.append((f"  [disc]        {f.name}  (DVD/Blu-ray copy, left alone)", "heading"))
    for f in plan.unreadable:
        lines.append((f"  [unreadable]  {f.name}  (left alone)", "error"))
    return lines


def plan_question(plan: Plan, root: Path) -> str:
    text = f"Move {plan.videos} video(s)"
    if plan.subtitles:
        text += f" and {plan.subtitles} subtitle file(s)"
    text += f" into:\n{root}"
    if plan.lost_subs:
        text += (f"\n\n{len(plan.lost_subs)} subtitle file(s) will not be moved, "
                 "and will be deleted with their folders.")
    if plan.renamed:
        text += f"\n\n{plan.renamed} will be renamed because the name is already taken."
    if plan.titled:
        text += f"\n\n{plan.titled} with a meaningless name will take their folder's name."
    if plan.multi:
        shown = ", ".join(f.name for f in plan.multi[:3])
        more = f" and {len(plan.multi) - 3} more" if len(plan.multi) > 3 else ""
        text += (f"\n\n{len(plan.multi)} folder(s) hold more than one video, such as a TV series: "
                 f"{shown}{more}. Those videos will all be moved too.")
    return text + "\n\nYou will be asked again before any folder is deleted."


def move_file(src: Path, dst: Path) -> None:
    # A rename is instant on the same drive, and fails rather than half-copying.
    if os.path.lexists(dst):
        raise FileExistsError(f"{dst.name} already exists")
    os.rename(src, dst)


def human_size(num_bytes: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num_bytes < 1024:
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024
    return f"{num_bytes:.1f} PB"


def write_csv(root: Path, results: list[Result]) -> Path:
    """Write scan results to a CSV file alongside the scanned folder."""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = root / f"media_cleanup_{timestamp}.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["Folder Name", "Status", "Size (Bytes)", "Size (Readable)", "Full Path"])
        for folder, status, size in results:
            writer.writerow([folder.name, status, size, human_size(size), str(folder)])
    return csv_path


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

def run_gui() -> None:
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    class App:
        def __init__(self, root: tk.Tk) -> None:
            self.root = root
            self.root.title("Media Folder Cleanup")
            self.root.minsize(680, 480)

            self._folder = tk.StringVar()
            self._create_csv = tk.BooleanVar(value=False)
            self._keep_subs = tk.BooleanVar(value=False)
            self._scanning = False
            self._results: list[Result] = []
            self._root_path = Path()
            self._samples: frozenset[Path] = frozenset()
            self._queue: queue.Queue = queue.Queue()

            self._build_ui()

        def _build_ui(self) -> None:
            pad = {"padx": 10, "pady": 5}

            # --- Folder row ---
            folder_frame = ttk.LabelFrame(self.root, text="Media Folder", padding=8)
            folder_frame.pack(fill="x", **pad)

            self._entry = ttk.Entry(folder_frame, textvariable=self._folder)
            self._entry.pack(side="left", fill="x", expand=True, padx=(0, 6))

            ttk.Button(folder_frame, text="Browse…", command=self._browse).pack(side="left")

            # --- Options row ---
            opts_frame = ttk.Frame(self.root)
            opts_frame.pack(fill="x", padx=10, pady=(0, 4))

            ttk.Checkbutton(
                opts_frame, text="Create CSV report after scan", variable=self._create_csv
            ).pack(side="left")
            ttk.Checkbutton(
                opts_frame, text="Keep subtitles (Full Cleanup)", variable=self._keep_subs
            ).pack(side="left", padx=(16, 0))

            # --- Cleanup buttons ---
            btn_frame = ttk.Frame(self.root)
            btn_frame.pack(fill="x", padx=10, pady=(2, 6))
            self._buttons = []
            for row, (text, help_text, command) in enumerate((
                ("Media Cleanup", "Find folders with no video left in them, then delete them.",
                 self._start_scan),
                ("Full Cleanup", "Move every video into the media folder itself, then delete the leftover folders.",
                 self._start_full),
            )):
                button = ttk.Button(btn_frame, text=text, command=command, width=16)
                button.grid(row=row, column=0, pady=2, sticky="w")
                ttk.Label(btn_frame, text=help_text).grid(row=row, column=1, padx=(8, 0), sticky="w")
                self._buttons.append(button)

            # --- Console ---
            console_frame = ttk.LabelFrame(self.root, text="Output", padding=4)
            console_frame.pack(fill="both", expand=True, padx=10, pady=(0, 4))

            self._console = scrolledtext.ScrolledText(
                console_frame, state="disabled", height=20,
                font=("Courier New", 9), wrap="none",
            )
            self._console.pack(fill="both", expand=True)

            # colour tags
            self._console.tag_config("ok",       foreground="#2a9d2a")
            self._console.tag_config("nomedia",   foreground="#cc4400")
            self._console.tag_config("heading",   foreground="#1a6fcc")
            self._console.tag_config("separator", foreground="#888888")
            self._console.tag_config("error",     foreground="#cc0000")
            self._console.tag_config("csv",       foreground="#7a4db5")

            # --- Status bar ---
            self._status = tk.StringVar(value="Ready.")
            ttk.Label(self.root, textvariable=self._status, anchor="w", relief="sunken").pack(
                fill="x", padx=10, pady=(0, 8), ipady=2
            )

        # ------------------------------------------------------------------

        def _browse(self) -> None:
            folder = filedialog.askdirectory(title="Select root media folder")
            if folder:
                self._folder.set(folder)

        def _log(self, text: str, tag: str = "") -> None:
            self._console.configure(state="normal")
            if tag:
                self._console.insert("end", text + "\n", tag)
            else:
                self._console.insert("end", text + "\n")
            self._console.see("end")
            self._console.configure(state="disabled")

        def _clear_console(self) -> None:
            self._console.configure(state="normal")
            self._console.delete("1.0", "end")
            self._console.configure(state="disabled")

        # ------------------------------------------------------------------

        def _set_buttons(self, state: str) -> None:
            for button in self._buttons:
                button.configure(state=state)

        def _begin(self) -> Path | None:
            """Check the chosen folder and get the window ready for a run."""
            folder_str = self._folder.get().strip()
            if not folder_str:
                messagebox.showwarning("No folder", "Please select a folder first.")
                return None
            root = Path(folder_str)
            if not root.is_dir():
                messagebox.showerror("Invalid folder", f"Not a directory:\n{root}")
                return None
            self._clear_console()
            self._root_path = root
            self._results = []
            self._samples = frozenset()
            return root

        def _run(self, worker, *args) -> None:
            """Run worker in the background and watch for its messages."""
            def guarded() -> None:
                try:
                    worker(*args)
                except Exception as exc:  # e.g. a network share dropping out
                    self._queue.put(("failed", str(exc)))

            self._set_buttons("disabled")
            threading.Thread(target=guarded, daemon=True).start()
            self.root.after(50, self._poll_queue)

        def _start_scan(self) -> None:
            root = self._begin()
            if root:
                self._status.set("Scanning…")
                self._run(self._scan_worker, root)

        def _start_full(self) -> None:
            root = self._begin()
            if not root:
                return
            problem = full_cleanup_problem(root)
            if problem:
                messagebox.showerror("Choose another folder", problem)
                return
            self._status.set("Looking for videos…")
            self._run(self._plan_worker, root, self._keep_subs.get())

        def _plan_worker(self, root: Path, keep_subs: bool) -> None:
            q = self._queue
            q.put(("log", f"Full cleanup: {root}", "heading"))
            subfolders = list_subfolders(root)
            total = len(subfolders)
            q.put(("log", f"Subfolders found: {total}\n", ""))
            plan = plan_full_cleanup(
                root, subfolders, keep_subs,
                lambda i, folder: q.put(("status", f"Looking {i}/{total}: {folder.name}")),
            )
            for text, tag in plan_lines(plan, root):
                q.put(("log", text, tag))
            q.put(("plan", plan))

        def _on_plan(self, plan: Plan) -> None:
            root = self._root_path
            self._samples = frozenset(plan.samples)
            if not plan.moves:
                self._log("No videos to move.\n")
            elif not messagebox.askyesno("Move videos?", plan_question(plan, root)):
                self._set_buttons("normal")
                self._status.set("Full cleanup cancelled — nothing was moved or deleted.")
                return
            self._run(self._move_worker, plan, root)

        def _move_worker(self, plan: Plan, root: Path) -> None:
            q = self._queue
            moved = errors = 0
            for i, (src, dst) in enumerate(plan.moves, 1):
                q.put(("status", f"Moving {i}/{len(plan.moves)}: {dst.name}"))
                try:
                    move_file(src, dst)
                    moved += 1
                except OSError as exc:
                    errors += 1
                    q.put(("log", f"  Could not move {src.relative_to(root)}: {exc}", "error"))
            if plan.moves:
                q.put(("log", f"\nMoved {moved} file(s)." + (f"  ({errors} error(s))" if errors else ""), "heading"))
                q.put(("log", "", ""))
            self._scan_worker(root, frozenset(plan.samples))

        def _scan_worker(self, root: Path, ignore: frozenset[Path] = frozenset()) -> None:
            q = self._queue
            q.put(("log", f"Scanning: {root}", "heading"))
            subfolders = list_subfolders(root)
            total = len(subfolders)
            q.put(("log", f"Subfolders found: {total}\n", ""))

            results: list[Result] = []
            for i, folder in enumerate(subfolders, 1):
                q.put(("status", f"Checking {i}/{total}: {folder.name}"))
                state, size = check_folder(folder, ignore)
                results.append((folder, state, size))
                q.put(("log", *result_line(folder, state, size)))

            q.put(("log", "", ""))
            for text, tag in summary_lines(results):
                q.put(("log", text, tag))
            q.put(("done", results))

        def _poll_queue(self) -> None:
            try:
                while True:
                    msg = self._queue.get_nowait()
                    kind = msg[0]

                    if kind == "log":
                        _, text, tag = msg
                        self._log(text, tag)

                    elif kind == "status":
                        self._status.set(msg[1])

                    elif kind == "done":
                        self._results = msg[1]
                        self._on_scan_complete()
                        return  # stop polling

                    elif kind == "plan":
                        self._on_plan(msg[1])
                        return

                    elif kind == "failed":
                        self._log(f"\nStopped: {msg[1]}", "error")
                        self._status.set("Stopped because of an error. No folders were deleted.")
                        self._set_buttons("normal")
                        return

            except queue.Empty:
                pass

            self.root.after(50, self._poll_queue)

        def _on_scan_complete(self) -> None:
            self._set_buttons("normal")
            self._status.set("Scan complete.")

            orphaned = [p for p, state, _ in self._results if state == NO_MEDIA]

            if self._create_csv.get():
                try:
                    csv_path = write_csv(self._root_path, self._results)
                    self._log(f"\nCSV saved: {csv_path}", "csv")
                except OSError as exc:
                    self._log(f"\nCSV could not be saved: {exc}", "error")

            if not orphaned:
                self._status.set("Scan complete — nothing to clean up.")
                return

            answer = messagebox.askyesno(
                "Delete folders?",
                f"{len(orphaned)} folder(s) contain no media files.\n\n"
                "Permanently delete them?",
            )
            if not answer:
                self._status.set("Scan complete — no folders deleted.")
                return

            self._status.set("Deleting…")
            self._log("", "")
            removed = 0
            errors = 0
            for folder in orphaned:
                try:
                    delete_folder(folder, self._samples)
                    self._log(f"  Deleted: {folder.name}", "nomedia")
                    removed += 1
                except OSError as exc:
                    self._log(f"  Error deleting {folder.name}: {exc}")
                    errors += 1

            summary = f"Deleted {removed} folder(s)."
            if errors:
                summary += f"  ({errors} error(s))"
            self._log(f"\n{summary}")
            self._status.set(summary)

    root_win = tk.Tk()
    App(root_win)
    root_win.mainloop()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def confirm(question: str) -> bool:
    return input(f"\n{question} [y/N]: ").strip().lower() == "y"


def run_cli(folder_str: str, delete: bool, full: bool = False, keep_subs: bool = False) -> None:
    root = Path(folder_str)
    if not root.exists():
        sys.exit(f"Error: path does not exist: {root}")
    if not root.is_dir():
        sys.exit(f"Error: not a directory: {root}")

    ignore: frozenset[Path] = frozenset()
    if full:
        problem = full_cleanup_problem(root)
        if problem:
            sys.exit(f"Error: {problem}")
        print(f"\nFull cleanup: {root}\n")
        plan = plan_full_cleanup(root, list_subfolders(root), keep_subs)
        ignore = frozenset(plan.samples)
        for text, _ in plan_lines(plan, root):
            print(text)
        if not delete:
            print(f"\n{plan.videos} video(s) and {plan.subtitles} subtitle file(s) would be moved.")
            print("Dry run — no changes made. Use --full --delete to move videos and remove folders.")
            return
        if not plan.moves:
            print("No videos to move.")
        elif not confirm(plan_question(plan, root) + "\n\nGo ahead?"):
            print("Aborted.")
            return
        for src, dst in plan.moves:
            try:
                move_file(src, dst)
            except OSError as exc:
                print(f"  Could not move {src.relative_to(root)}: {exc}")

    subfolders = list_subfolders(root)
    print(f"\nScanning: {root}")
    print(f"Subfolders found: {len(subfolders)}\n")

    results: list[Result] = []
    for folder in subfolders:
        state, size = check_folder(folder, ignore)
        results.append((folder, state, size))
        print(result_line(folder, state, size)[0])

    print()
    for text, _ in summary_lines(results):
        print(text)
    orphaned = [p for p, state, _ in results if state == NO_MEDIA]

    if not orphaned:
        print("\nNothing to clean up.")
        return

    if not delete:
        print("\nDry run — no changes made. Use --delete to remove folders.")
        return

    if not confirm(f"Permanently delete {len(orphaned)} folder(s)?"):
        print("Aborted.")
        return

    removed = errors = 0
    for folder in orphaned:
        try:
            delete_folder(folder, ignore)
            print(f"  Deleted: {folder.name}")
            removed += 1
        except OSError as exc:
            print(f"  Error deleting {folder.name}: {exc}")
            errors += 1

    print(f"\nDeleted {removed} folder(s)." + (f"  ({errors} error(s))" if errors else ""))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Find and optionally remove media subfolders that contain no media files."
    )
    parser.add_argument("folder", nargs="?", help="Root folder to scan (omit for GUI).")
    parser.add_argument("--delete", action="store_true", help="Delete empty media folders.")
    parser.add_argument("--full", action="store_true",
                        help="Move every video into the root folder first (add --delete to make changes).")
    parser.add_argument("--keep-subtitles", action="store_true",
                        help="With --full, move subtitles along with their videos instead of deleting them.")
    args = parser.parse_args()

    if args.folder:
        run_cli(args.folder, args.delete, args.full, args.keep_subtitles)
    else:
        run_gui()


if __name__ == "__main__":
    main()
