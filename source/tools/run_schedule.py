"""Prepare a playback folder aligned to the operator's actual start time."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import math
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
BLACK_LEAD_ASSET_ROOT = PROJECT_ROOT / "source" / "assets" / "black_lead_ins"
BLACK_WIDTH, BLACK_HEIGHT, FRAME_RATE = 1920, 1080, 30
EARLIEST_ALLOWED_START = "04:00:00"
BLACK_LEAD_TOLERANCE_SECONDS = 10.0
BLACK_LEAD_ASSET_SPECS = (
    ("black_30m.mp4", 1800, "30m"),
    ("black_15m.mp4", 900, "15m"),
    ("black_10m.mp4", 600, "10m"),
    ("black_5m.mp4", 300, "5m"),
    ("black_2m.mp4", 120, "2m"),
    ("black_1m.mp4", 60, "1m"),
    ("black_30s.mp4", 30, "30s"),
    ("black_15s.mp4", 15, "15s"),
    ("black_10s.mp4", 10, "10s"),
)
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
        raise RunError(f"No rendered schedule manifest found under {root}. Run 33_RENDER.bat first.")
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


def _load_black_lead_assets(ffprobe: str) -> list[dict]:
    """Require and verify every shipped black lead-in asset before adjusting a render."""
    assets: list[dict] = []
    try:
        actual_names = {path.name for path in BLACK_LEAD_ASSET_ROOT.iterdir() if path.is_file()}
    except OSError as exc:
        raise RunError(f"Required black lead-in asset folder is missing or unavailable: {BLACK_LEAD_ASSET_ROOT}") from exc
    missing = [name for name, _, _ in BLACK_LEAD_ASSET_SPECS if name not in actual_names]
    if missing:
        names = ", ".join(missing)
        raise RunError(
            f"Required black lead-in asset missing or renamed: {names}. "
            f"Expected all nine files under {BLACK_LEAD_ASSET_ROOT}."
        )

    for name, expected_seconds, label in BLACK_LEAD_ASSET_SPECS:
        path = BLACK_LEAD_ASSET_ROOT / name
        try:
            result = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries",
                 "format=duration:stream=codec_type,codec_name,profile,level,pix_fmt,width,height,avg_frame_rate",
                 "-of", "json", str(path)],
                check=True, capture_output=True, text=True, timeout=120,
            )
            metadata = json.loads(result.stdout)
            duration = float(metadata["format"]["duration"])
            streams = metadata["streams"]
        except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired,
                json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            detail = getattr(exc, "stderr", None) or str(exc)
            raise RunError(f"Required black lead-in asset failed inspection: {name}: {detail}") from exc

        video_streams = [stream for stream in streams if stream.get("codec_type") == "video"]
        audio_streams = [stream for stream in streams if stream.get("codec_type") == "audio"]
        if (not math.isfinite(duration)
                or abs(duration - expected_seconds) > 0.001
                or len(video_streams) != 1
                or audio_streams
                or video_streams[0].get("codec_name") != "h264"
                or video_streams[0].get("profile") not in {"Baseline", "Constrained Baseline"}
                or video_streams[0].get("level") != 40
                or video_streams[0].get("pix_fmt") != "yuv420p"
                or video_streams[0].get("width") != BLACK_WIDTH
                or video_streams[0].get("height") != BLACK_HEIGHT
                or video_streams[0].get("avg_frame_rate") != f"{FRAME_RATE}/1"):
            raise RunError(
                f"Required black lead-in asset failed duration/format verification: {name} "
                f"(duration {duration:.3f}s; expected {expected_seconds}s, 1080p30 H.264 Baseline)."
            )
        assets.append({
            "filename": name,
            "path": path,
            "label": label,
            "duration_seconds": duration,
            "frames": int(round(duration * FRAME_RATE)),
        })
    return assets


def _select_black_lead_assets(required_seconds: float, assets: list[dict]) -> tuple[list[dict], float]:
    """Find the fewest clips whose verified total is within the permitted offset."""
    target_frames = int(round(required_seconds * FRAME_RATE))
    tolerance_frames = int(round(BLACK_LEAD_TOLERANCE_SECONDS * FRAME_RATE))
    maximum_frames = target_frames + tolerance_frames
    unavailable = maximum_frames + 1
    counts = [unavailable] * (maximum_frames + 1)
    previous_asset = [-1] * (maximum_frames + 1)
    counts[0] = 0
    sorted_assets = sorted(assets, key=lambda asset: (-asset["frames"], asset["filename"]))

    for total_frames in range(1, maximum_frames + 1):
        for index, asset in enumerate(sorted_assets):
            prior_frames = total_frames - asset["frames"]
            if prior_frames < 0 or counts[prior_frames] == unavailable:
                continue
            candidate_count = counts[prior_frames] + 1
            if (candidate_count < counts[total_frames]
                    or (candidate_count == counts[total_frames]
                        and (previous_asset[total_frames] < 0 or index < previous_asset[total_frames]))):
                counts[total_frames] = candidate_count
                previous_asset[total_frames] = index

    minimum_frames = max(1, target_frames - tolerance_frames)
    candidates = [frame_count for frame_count in range(minimum_frames, maximum_frames + 1)
                  if counts[frame_count] != unavailable]
    if not candidates:
        raise RunError(
            f"No combination of the required black clips can match {required_seconds:.3f}s "
            f"within ±{BLACK_LEAD_TOLERANCE_SECONDS:.0f}s."
        )
    selected_frames = min(
        candidates,
        key=lambda frame_count: (counts[frame_count], abs(frame_count - target_frames), -frame_count),
    )
    selected: list[dict] = []
    remaining_frames = selected_frames
    while remaining_frames:
        asset_index = previous_asset[remaining_frames]
        if asset_index < 0:
            raise RunError("Could not reconstruct the selected black lead-in clip combination.")
        asset = sorted_assets[asset_index]
        selected.append(asset)
        remaining_frames -= asset["frames"]
    selected.sort(key=lambda asset: (-asset["frames"], asset["filename"]))
    actual_seconds = selected_frames / FRAME_RATE
    return selected, actual_seconds


def _copy_black_lead_assets(
    render_directory: Path,
    selected_assets: list[dict],
    ffprobe: str,
) -> list[dict]:
    """Copy selected verified assets into the render folder with a sortable prefix."""
    width = max(2, len(str(len(selected_assets))))
    copies: list[tuple[dict, Path]] = []
    for index, asset in enumerate(selected_assets, 1):
        filename = f"0000_EARLY_START_BLACK_{index:0{width}d}_{asset['label']}.mp4"
        destination = render_directory / filename
        if destination.exists():
            raise RunError(f"Black lead-in destination already exists; refusing to overwrite it: {destination}")
        copies.append((asset, destination))

    staging_directory = render_directory.parent / f".{render_directory.name}_lead_staging-{uuid.uuid4().hex}"
    created: list[Path] = []
    staged: list[Path] = []
    try:
        staging_directory.mkdir()
        rows: list[dict] = []
        for index, (asset, destination) in enumerate(copies, 1):
            temporary = staging_directory / f"{index:02d}_{asset['label']}.mp4"
            staged.append(temporary)
            shutil.copy2(asset["path"], temporary)
            if temporary.stat().st_size != asset["path"].stat().st_size:
                raise RunError(f"Copied black lead-in asset size did not match its source: {asset['filename']}")
            copied_duration = _probe_duration(ffprobe, temporary)
            if abs(copied_duration - asset["duration_seconds"]) > 0.001:
                raise RunError(f"Copied black lead-in duration did not match its source: {asset['filename']}")
            os.replace(temporary, destination)
            staged.remove(temporary)
            created.append(destination)
            rows.append({
                "sequence": 0,
                "filename": destination.name,
                "media_type": "black_lead_in",
                "actual_duration": copied_duration,
                "drift": 0.0,
                "source_asset_filename": asset["filename"],
            })
            print(f"       PASS — copied {asset['filename']} as {destination.name}", flush=True)
        staging_directory.rmdir()
        return rows
    except BaseException:
        for path in staged + created:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            staging_directory.rmdir()
        except OSError:
            pass
        raise


def _show_time_confirmation(current: str) -> bool:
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
    print("PLEASE VERIFY THE COMPUTER'S LOCAL TIME BEFORE ADJUSTMENT")
    for row in range(7):
        art = "  ".join(digits[char][row] for char in current)
        print(f"{YELLOW}{art}{RESET}")
    print(f"Displayed time: {YELLOW}{current}{RESET}")
    print("=" * 58)
    return input("Is this the correct local time? (y/n): ").strip().lower() == "y"


def prepare(manifest_path: Path) -> Path:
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

    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise RunError("FFprobe was not found on PATH; it is required to verify the black lead-in assets.")
    black_assets = _load_black_lead_assets(ffprobe)

    current = datetime.now().astimezone().strftime("%H:%M:%S")
    current_seconds = _clock_seconds(current)
    earliest_seconds = _clock_seconds(EARLIEST_ALLOWED_START)
    if current_seconds < earliest_seconds:
        raise RunError(
            f"FATAL: start time {current} is before the 04:00:00 earliest allowed time; "
            "the playlist was not adjusted."
        )
    if not _show_time_confirmation(current):
        raise RunError("Please correct the computer clock, then run 44_RUN.bat again.")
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
    if skip > 0 and not ffmpeg:
        raise RunError("FFmpeg was not found on PATH; it is required to trim the first late-start clip.")
    print(f"\nSchedule start: {manifest['broadcast_start_timestamp']}")
    print(f"Rendered runtime: {total / 3600:.2f} hours")
    if lead > 0:
        print(f"Early start: requested black lead-in is {lead:.0f} seconds.")
    else:
        print(f"Late start: preparing clips after skipping {skip / 60:.1f} minutes.")
    print(f"Adjusting rendered clips in place under {render_directory}.", flush=True)
    removed_rows: list[dict] = []
    adjusted_rows = list(rows)
    black_lead_seconds_added = 0.0
    black_lead_offset_seconds = 0.0
    if lead > 0:
        selected_assets, selected_duration = _select_black_lead_assets(lead, black_assets)
        black_lead_offset_seconds = selected_duration - lead
        if abs(black_lead_offset_seconds) > BLACK_LEAD_TOLERANCE_SECONDS:
            raise RunError(
                f"Selected black lead-in offset {black_lead_offset_seconds:+.3f}s exceeds "
                f"the allowed ±{BLACK_LEAD_TOLERANCE_SECONDS:.0f}s."
            )
        black_rows = _copy_black_lead_assets(render_directory, selected_assets, ffprobe)
        black_lead_seconds_added = sum(float(row["actual_duration"]) for row in black_rows)
        black_lead_offset_seconds = black_lead_seconds_added - lead
        if abs(black_lead_offset_seconds) > BLACK_LEAD_TOLERANCE_SECONDS:
            raise RunError(
                f"Copied black lead-in offset {black_lead_offset_seconds:+.3f}s exceeds "
                f"the allowed ±{BLACK_LEAD_TOLERANCE_SECONDS:.0f}s."
            )
        adjusted_rows[0:0] = black_rows
        offset_color = GREEN if abs(black_lead_offset_seconds) < 0.001 else YELLOW
        offset_description = (
            "black longer than requested" if black_lead_offset_seconds > 0.001
            else "black shorter than requested" if black_lead_offset_seconds < -0.001
            else "exact duration"
        )
        print(
            f"{GREEN}EARLY START PASS{RESET} — requested {lead:.3f}s; "
            f"black lead-in {black_lead_seconds_added:.3f}s; offset "
            f"{offset_color}{black_lead_offset_seconds:+.3f}s{RESET} "
            f"({offset_description}; allowed ±{BLACK_LEAD_TOLERANCE_SECONDS:.0f}s).",
            flush=True,
        )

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
        "early_black_seconds_requested": lead,
        "early_black_seconds_added": black_lead_seconds_added,
        "early_black_offset_seconds": black_lead_offset_seconds,
        "early_black_filenames": [row["filename"] for row in adjusted_rows
                                   if row.get("media_type") == "black_lead_in"],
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
    args = parser.parse_args()
    try:
        prepare(args.manifest or latest_manifest())
        return 0
    except RunError as exc:
        print(f"{RED}RUN-001 - {exc}{RESET}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"{RED}RUN-900 - Unexpected Step 3 error: {exc}{RESET}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
