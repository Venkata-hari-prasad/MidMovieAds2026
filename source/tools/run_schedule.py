"""Prepare a playback folder aligned to the operator's actual start time."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import uuid

PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUTPUT_ROOT = PROJECT_ROOT / "videos" / "output"
RENDER_ROOT = OUTPUT_ROOT / "renders"
MANIFEST_ROOT = OUTPUT_ROOT / "render_manifests"
BLACK_WIDTH, BLACK_HEIGHT, FRAME_RATE = 1920, 1080, 30
EARLIEST_ALLOWED_START = "04:00:00"
GREEN = "\033[1;32m"
YELLOW = "\033[1;33m"
RED = "\033[1;31m"
RESET = "\033[0m"


class RunError(ValueError):
    pass


def _enable_ansi_colors() -> None:
    """Enable ANSI color output in Windows consoles when supported."""
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetConsoleMode.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetConsoleMode.restype = wintypes.BOOL
        kernel32.SetConsoleMode.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.SetConsoleMode.restype = wintypes.BOOL
        for standard_handle in (-11, -12):  # stdout and stderr
            handle = kernel32.GetStdHandle(wintypes.DWORD(standard_handle))
            mode = wintypes.DWORD()
            if handle and kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)
    except (AttributeError, OSError, OverflowError):
        # ANSI color remains best-effort on older or redirected consoles.
        pass


def _clock_seconds(value: str) -> int:
    try:
        parts = [int(part) for part in value.split(":")]
        if len(parts) != 3:
            raise ValueError
        hour, minute, second = parts
        if not (0 <= hour < 24 and 0 <= minute < 60 and 0 <= second < 60):
            raise ValueError
        return hour * 3600 + minute * 60 + second
    except (AttributeError, TypeError, ValueError) as exc:
        raise RunError(f"Invalid time {value!r}; expected HH:MM:SS.") from exc


def latest_manifest(root: Path = MANIFEST_ROOT) -> Path:
    manifests = list(root.glob("*.json")) if root.is_dir() else []
    if not manifests:
        raise RunError(f"No rendered schedule manifest found under {root}. Run VIDEOS.bat first.")
    return max(manifests, key=lambda path: path.stat().st_mtime).resolve()


def _resolve_render_directory(manifest_path: Path, manifest: dict) -> Path:
    """Resolve the video-only folder referenced by a sidecar manifest."""
    raw_directory = manifest.get("render_directory")
    if isinstance(raw_directory, str) and raw_directory.strip():
        render_directory = Path(raw_directory)
        if not render_directory.is_absolute():
            render_directory = manifest_path.parent / render_directory
    elif manifest_path.parent.name.casefold().endswith("_rendered"):
        # Compatibility for a legacy manifest still stored inside its render folder.
        render_directory = manifest_path.parent
    elif manifest_path.stem.casefold().endswith("_rendered"):
        # Compatibility for moved legacy manifests named after their render folder.
        render_directory = manifest_path.parent.parent / "renders" / manifest_path.stem
    else:
        raise RunError("Render manifest does not identify its rendered video folder.")

    render_directory = render_directory.expanduser().resolve()
    output_root = manifest_path.parent.parent.resolve()
    try:
        render_directory.relative_to(output_root)
    except ValueError as exc:
        raise RunError("Render manifest points outside its output directory; refusing to adjust files.") from exc
    if not render_directory.name.casefold().endswith("_rendered") or not render_directory.is_dir():
        raise RunError(f"Rendered video folder is missing or invalid: {render_directory}")
    return render_directory


def _run(command: list[str]) -> None:
    try:
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=2 * 60 * 60)
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        raise RunError(f"Media adjustment failed: {detail}") from exc


def _probe_duration(ffprobe: str, path: Path) -> float:
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            check=True, capture_output=True, text=True, timeout=120,
        )
        duration = float(result.stdout.strip())
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError) as exc:
        raise RunError(f"Could not verify adjusted clip duration for {path}: {exc}") from exc
    if duration <= 0:
        raise RunError(f"FFprobe reported a non-positive duration for {path}.")
    return duration


def _show_time_confirmation(current: str, simulated: bool = False) -> bool:
    """Display the clock prominently and require explicit operator confirmation."""
    digits = {
        "0": (" ███ ", "██ ██", "██ ██", "██ ██", "██ ██", "██ ██", " ███ "),
        "1": ("  ██ ", " ███ ", "  ██ ", "  ██ ", "  ██ ", "  ██ ", " ████"),
        "2": (" ███ ", "██ ██", "    ██", "   ██ ", "  ██  ", " ██   ", "██████"),
        "3": ("████ ", "    ██", "    ██", " ████ ", "    ██", "    ██", "████ "),
        "4": ("██  ██", "██  ██", "██  ██", "██████", "    ██", "    ██", "    ██"),
        "5": ("██████", "██    ", "██    ", "█████ ", "    ██", "    ██", "█████ "),
        "6": (" ████ ", "██    ", "██    ", "█████ ", "██  ██", "██  ██", " ████ "),
        "7": ("██████", "    ██", "   ██ ", "  ██  ", " ██   ", " ██   ", " ██   "),
        "8": (" ████ ", "██  ██", "██  ██", " ████ ", "██  ██", "██  ██", " ████ "),
        "9": (" ████ ", "██  ██", "██  ██", " █████", "    ██", "    ██", " ████ "),
        ":": ("      ", "  ██  ", "  ██  ", "      ", "  ██  ", "  ██  ", "      "),
    }
    print("\n" + "=" * 58)
    if simulated:
        print("TEST MODE — VERIFY THE SIMULATED TIME BEFORE ADJUSTMENT")
    else:
        print("PLEASE VERIFY THE COMPUTER'S LOCAL TIME BEFORE ADJUSTMENT")
    for row in range(7):
        art = "  ".join(digits[char][row] for char in current)
        print(f"{YELLOW}{art}{RESET}")
    print(f"Displayed time: {YELLOW}{current}{RESET}")
    print("=" * 58)
    prompt = "Use this simulated time? (y/n): " if simulated else "Is this the correct local time? (y/n): "
    return input(prompt).strip().lower() == "y"


def prepare(manifest_path: Path, now_text: str | None = None) -> Path:
    manifest_path = manifest_path.expanduser().resolve()
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        start = _clock_seconds(manifest["broadcast_start_timestamp"])
        rows = manifest["files"]
        total = float(manifest["rendered_duration_seconds"])
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, RunError):
            raise
        raise RunError(f"Invalid render manifest {manifest_path}: {exc}") from exc
    if not isinstance(rows, list) or not rows or total <= 0:
        raise RunError("Render manifest has no usable rendered clips.")
    render_directory = _resolve_render_directory(manifest_path, manifest)
    if manifest.get("step3_adjustment"):
        raise RunError("This rendered playlist was already adjusted by Step 3; refusing to adjust it twice.")
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("filename"), str):
            raise RunError("Render manifest contains an invalid clip entry.")
        if not (render_directory / row["filename"]).is_file():
            raise RunError(f"Rendered clip is missing: {row['filename']}")

    current = now_text or datetime.now().astimezone().strftime("%H:%M:%S")
    current_seconds = _clock_seconds(current)
    earliest_seconds = _clock_seconds(EARLIEST_ALLOWED_START)
    if current_seconds < earliest_seconds:
        raise RunError(
            f"FATAL: start time {current} is before the 04:00:00 earliest allowed time; "
            "the playlist was not adjusted."
        )
    if not _show_time_confirmation(current, simulated=now_text is not None):
        raise RunError("Please correct the computer clock, then run RUN.bat again.")
    elapsed = current_seconds - start
    if elapsed < 0:
        # This tool is for today's broadcast; a pre-start reading is an early start.
        skip = 0.0
        lead = float(-elapsed)
    else:
        skip, lead = float(elapsed), 0.0
    if skip >= total:
        raise RunError("The rendered schedule has fully elapsed; there is nothing left to prepare.")
    lost_fraction = skip / total
    if lost_fraction > 0.75:
        raise RunError(f"FATAL: {lost_fraction:.1%} of the rendered schedule has elapsed (>75%).")
    if lost_fraction > 0.50:
        print(f"WARNING: this removes {lost_fraction:.1%} of the rendered schedule.")
        if input("Continue? (y/n): ").strip().lower() != "y":
            raise RunError("Operator cancelled schedule adjustment.")

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RunError("FFmpeg was not found on PATH.")
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RunError("FFprobe was not found on PATH; it is required to verify the adjusted clip.")
    print(f"\nSchedule start: {manifest['broadcast_start_timestamp']}")
    print(f"Rendered runtime: {total / 3600:.2f} hours")
    if lead > 0:
        print(f"Early start: generating {lead:.0f} seconds of black lead-in.")
    else:
        print(f"Late start: preparing clips after skipping {skip / 60:.1f} minutes.")
    print(f"Adjusting rendered clips in place under {render_directory}.", flush=True)
    width = 4 if len(rows) > 999 else 3
    removed_rows: list[dict] = []
    adjusted_rows = list(rows)
    if lead > 0:
        black_path = render_directory / f"{0:0{width}d}_EARLY_START_BLACK.mp4"
        temporary_black_path = render_directory / f".{black_path.stem}.generating-{uuid.uuid4().hex}.mp4"
        print(f"Generating {black_path.name} ({lead:.0f}s black lead-in)...", flush=True)
        expected_frames = round(lead * FRAME_RATE)
        try:
            _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "lavfi", "-i",
                  f"color=c=black:s={BLACK_WIDTH}x{BLACK_HEIGHT}:r={FRAME_RATE}:d={lead:.3f}",
                  "-t", f"{lead:.3f}", "-frames:v", str(expected_frames),
                  "-an", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                  "-movflags", "+faststart", "-n", str(temporary_black_path)])
            black_duration = _probe_duration(ffprobe, temporary_black_path)
            duration_tolerance = 1 / FRAME_RATE + 0.001
            if abs(black_duration - lead) > duration_tolerance:
                raise RunError(
                    f"Generated black lead-in is {black_duration:.3f}s; expected {lead:.3f}s."
                )
            os.replace(temporary_black_path, black_path)
        except BaseException:
            try:
                temporary_black_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        print(f"Verified black lead-in duration: {black_duration:.3f}s", flush=True)
        adjusted_rows.insert(0, {
            "sequence": 0,
            "filename": black_path.name,
            "media_type": "black_lead_in",
            "actual_duration": black_duration,
            "drift": 0.0,
        })

    remaining = skip
    planned_clips = len(rows)
    for index, row in enumerate(rows, 1):
        source = render_directory / row["filename"]
        duration = float(row["actual_duration"])
        if remaining >= duration - 0.001:
            print(f"[{index}/{planned_clips}] removing elapsed clip: {source.name}", flush=True)
            try:
                source.unlink()
            except OSError as exc:
                raise RunError(f"Could not remove elapsed rendered clip {source}: {exc}") from exc
            removed_rows.append(row)
            adjusted_rows.remove(row)
            remaining -= duration
            continue
        if remaining > 0.001:
            # Render to a sibling temporary file, then replace the original clip.
            temporary = source.with_name(f".{source.stem}.step3-{datetime.now().strftime('%H%M%S%f')}{source.suffix}")
            print(f"[{index}/{planned_clips}] trimming {remaining:.1f}s from {source.name} in place...", flush=True)
            _run([ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-ss", f"{remaining:.3f}",
                  "-i", str(source), "-map", "0", "-c:v", "libx264", "-preset", "veryfast",
                  "-crf", "18", "-c:a", "aac", "-avoid_negative_ts", "make_zero", "-n", str(temporary)])
            try:
                os.replace(temporary, source)
            except OSError as exc:
                raise RunError(f"Could not replace trimmed clip {source} with {temporary}: {exc}") from exc
            row["actual_duration"] = _probe_duration(ffprobe, source)
            row["step3_trimmed_seconds"] = remaining
            remaining = 0
        print(f"[{index}/{planned_clips}] keeping: {source.name}", flush=True)
    if not adjusted_rows:
        raise RunError("No clips remain after adjustment.")
    manifest["files"] = adjusted_rows
    manifest["rendered_duration_seconds"] = sum(float(row["actual_duration"]) for row in adjusted_rows)
    manifest["step3_adjustment"] = {
        "adjusted_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "confirmed_system_time": current,
        "elapsed_schedule_seconds_removed": skip,
        "early_black_seconds_added": lead,
        "removed_clip_filenames": [row["filename"] for row in removed_rows],
    }
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    final_time = datetime.now().astimezone().strftime("%H:%M:%S")
    print(f"\n{GREEN}{'=' * 58}{RESET}")
    print(f"{GREEN}STEP 3 COMPLETE — RENDERED PLAYLIST ADJUSTED{RESET}")
    print(f"{GREEN}Playlist folder: {render_directory}{RESET}")
    print(f"{GREEN}Start VMix with this playlist as soon as possible.{RESET}")
    print(f"{GREEN}Current system time: {final_time}{RESET}")
    print(f"{GREEN}{'=' * 58}{RESET}")
    return render_directory


def main() -> int:
    _enable_ansi_colors()
    parser = argparse.ArgumentParser(description="Align the rendered playlist to the actual start time.")
    parser.add_argument("--manifest", type=Path, help="Use a specific render_manifest.json.")
    parser.add_argument("--now", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        simulated_time = args.now
        if simulated_time is None:
            print("TEST TIME OVERRIDE: This value controls how RUN adjusts the rendered playlist.")
            while True:
                candidate = input("Enter simulated local time (HH:MM:SS, 24-hour): ").strip()
                try:
                    _clock_seconds(candidate)
                except RunError as exc:
                    print(f"{RED}Invalid time: {exc}{RESET}")
                    continue
                simulated_time = candidate
                break
        prepare(args.manifest or latest_manifest(), simulated_time)
        return 0
    except RunError as exc:
        print(f"{RED}RUN-001 - {exc}{RESET}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"{RED}RUN-900 - Unexpected Step 3 error: {exc}{RESET}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
