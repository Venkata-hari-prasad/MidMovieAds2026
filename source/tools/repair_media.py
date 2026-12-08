"""Scan project media durations and remux container-duration mismatches."""

from __future__ import annotations

import csv
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parents[2]
MEDIA_ROOT = PROJECT_ROOT / "videos"
MEDIA_CATEGORIES = ("movies", "ads", "dev-songs", "movie-songs", "songs")
SUPPORTED_EXTENSIONS = {".mp4", ".mkv"}
REPAIR_THRESHOLD_SECONDS = 1.0
WARNING_THRESHOLD_SECONDS = 0.05


def _enable_ansi_colors() -> bool:
    """Enable ANSI colors on supported terminals, including Windows consoles."""
    if not sys.stdout.isatty() or os.environ.get("NO_COLOR") is not None:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = ctypes.c_uint()
            if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                return False
            return bool(kernel32.SetConsoleMode(handle, mode.value | 0x0004))  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
        except (AttributeError, OSError):
            return False
    return True


def _color(text: str, code: str, enabled: bool) -> str:
    return f"\033[{code}m{text}\033[0m" if enabled else text


class RepairError(RuntimeError):
    """Raised when a media file cannot be safely inspected or repaired."""


def _run_probe_info(
    ffprobe: str,
    media_path: Path,
) -> tuple[float | None, list[tuple[int, str, str]], bool]:
    result = subprocess.run(
        [
            ffprobe, "-v", "error", "-show_entries",
            "format=duration:stream=index,codec_type,codec_name",
            "-of", "json", str(media_path),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RepairError(f"FFprobe returned no usable stream metadata: {result.stderr.strip() or exc}") from exc
    streams = payload.get("streams")
    if not isinstance(streams, list):
        raise RepairError("FFprobe did not return a stream list.")
    av_streams: list[tuple[int, str, str]] = []
    for stream in streams:
        if stream.get("codec_type") in {"video", "audio"}:
            try:
                stream_index = int(stream["index"])
            except (KeyError, TypeError, ValueError) as exc:
                raise RepairError("FFprobe returned a media stream without a valid index.") from exc
            av_streams.append((
                stream_index,
                str(stream["codec_type"]),
                str(stream.get("codec_name", "")),
            ))
    raw_duration = payload.get("format", {}).get("duration")
    try:
        duration = float(raw_duration)
    except (TypeError, ValueError):
        duration = None
    if duration is not None and (not math.isfinite(duration) or duration <= 0):
        duration = None
    if not av_streams:
        raise RepairError("No audio or video streams were found.")
    if not any(kind == "video" for _, kind, _ in av_streams):
        raise RepairError("No video stream was found; this system requires video media files.")
    if not any(kind == "video" for _, kind, _ in av_streams):
        raise RepairError("No video stream was found; this system requires video media files.")
    return duration, av_streams, result.returncode == 0


def _scan_packets(
    ffprobe: str,
    media_path: Path,
    av_stream_indices: set[int],
) -> dict[str, Any]:
    """Read all packets and calculate the media span without buffering packet output."""
    counts: dict[int, int] = {}
    starts: list[float] = []
    ends: list[float] = []
    bad_rows = 0
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as error_log:
        process = subprocess.Popen(
            [
                ffprobe, "-v", "error", "-show_packets",
                "-show_entries", "packet=stream_index,pts_time,dts_time,duration_time",
                "-of", "csv=p=0", str(media_path),
            ],
            stdout=subprocess.PIPE,
            stderr=error_log,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1024 * 1024,
        )
        assert process.stdout is not None
        for row in csv.reader(process.stdout):
            if len(row) < 4:
                bad_rows += 1
                continue
            try:
                stream_index = int(row[0])
                if stream_index not in av_stream_indices:
                    continue
                pts = float(row[1]) if row[1] not in {"", "N/A"} else None
                dts = float(row[2]) if row[2] not in {"", "N/A"} else None
                packet_duration = float(row[3]) if row[3] not in {"", "N/A"} else 0.0
            except ValueError:
                bad_rows += 1
                continue
            timestamp = pts if pts is not None else dts
            if timestamp is None or not math.isfinite(timestamp):
                bad_rows += 1
                continue
            if not math.isfinite(packet_duration) or packet_duration < 0:
                packet_duration = 0.0
            counts[stream_index] = counts.get(stream_index, 0) + 1
            starts.append(timestamp)
            ends.append(timestamp + packet_duration)
        return_code = process.wait()
        error_log.seek(0)
        stderr = error_log.read().strip()
    if not counts or not starts:
        raise RepairError(f"FFprobe found no readable audio/video packets. {stderr}".strip())
    span = max(ends) - min(starts)
    if not math.isfinite(span) or span <= 0:
        raise RepairError(f"FFprobe calculated an invalid packet time span. {stderr}".strip())
    return {
        "duration_seconds": span,
        "packet_counts": counts,
        "scan_ok": return_code == 0 and bad_rows == 0,
        "scan_error": stderr or (f"{bad_rows} packet rows were malformed." if bad_rows else None),
    }


def _remux(ffmpeg: str, source: Path, temporary_output: Path) -> None:
    command = [
        ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-xerror",
        "-i", str(source),
        "-map", "0:v?", "-map", "0:a?",
        "-c", "copy", "-map_metadata", "0", "-map_chapters", "0",
    ]
    if source.suffix.lower() == ".mp4":
        command.extend(["-movflags", "+faststart"])
    command.extend(["-n", str(temporary_output)])
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=6 * 60 * 60)
    if result.returncode != 0:
        raise RepairError(f"FFmpeg remux failed: {(result.stderr or result.stdout).strip()}")
    if not temporary_output.is_file() or temporary_output.stat().st_size == 0:
        raise RepairError("FFmpeg did not produce a non-empty repaired candidate.")


def _repair_destination(path: Path, category: str) -> Path:
    source_id = hashlib.sha256(str(path.resolve()).casefold().encode("utf-8")).hexdigest()[:20]
    return MEDIA_ROOT / "output" / "repaired" / category / f"{source_id}{path.suffix.lower()}"


def _process_file(ffmpeg: str, ffprobe: str, path: Path, category: str) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "category": category,
        "path": str(path),
        "status": "FATAL",
        "reported_duration_seconds": None,
        "scanned_duration_seconds": None,
        "initial_offset_seconds": None,
        "final_offset_seconds": None,
        "changed": False,
        "message": "",
    }
    try:
        source_stat = path.stat()
        entry["source_size_bytes"] = source_stat.st_size
        entry["source_mtime_ns"] = source_stat.st_mtime_ns
    except OSError as exc:
        entry["message"] = f"Could not read source file metadata: {exc}"
        return entry
    try:
        reported_duration, source_streams, source_probe_ok = _run_probe_info(ffprobe, path)
        entry["reported_duration_seconds"] = reported_duration
    except (RepairError, OSError, subprocess.TimeoutExpired) as exc:
        reported_duration = None
        source_streams = []
        source_probe_ok = False
        entry["message"] = str(exc)

    try:
        source_scan = _scan_packets(ffprobe, path, {stream[0] for stream in source_streams})
        entry["scanned_duration_seconds"] = source_scan["duration_seconds"]
    except (RepairError, OSError, subprocess.TimeoutExpired, csv.Error) as exc:
        source_scan = None
        entry["message"] = "; ".join(part for part in (entry["message"], str(exc)) if part)

    if reported_duration is not None and source_scan is not None:
        offset = reported_duration - source_scan["duration_seconds"]
        entry["initial_offset_seconds"] = offset
        needs_repair = (
            abs(offset) > REPAIR_THRESHOLD_SECONDS
            or not source_scan["scan_ok"]
            or not source_probe_ok
        )
    else:
        offset = None
        needs_repair = True

    if not needs_repair and source_scan is not None:
        entry["final_offset_seconds"] = offset
        if abs(offset or 0.0) > WARNING_THRESHOLD_SECONDS:
            entry["status"] = "WARNING"
            entry["message"] = (
                f"Duration offset {offset:+.3f}s is within the allowed "
                f"±{REPAIR_THRESHOLD_SECONDS:.1f}s range; no remux was needed."
            )
        else:
            entry["status"] = "PASS"
            entry["message"] = "Duration metadata agrees with the full packet scan."
        return entry

    if source_scan is None:
        entry["status"] = "FATAL"
        entry["message"] = "Could not calculate source packet duration; original left untouched."
        return entry
    if not source_streams:
        entry["status"] = "FATAL"
        entry["message"] = "Could not identify source audio/video streams; original left untouched."
        return entry

    repaired_path = _repair_destination(path, category)
    temp_path = repaired_path.with_name(f".{repaired_path.stem}.repair-{uuid.uuid4().hex}{repaired_path.suffix}")
    try:
        repaired_path.parent.mkdir(parents=True, exist_ok=True)
        _remux(ffmpeg, path, temp_path)
        if not source_scan["scan_ok"]:
            raise RepairError(
                "A remux candidate was created, but the full source scan reported errors, "
                "so completeness cannot be proven."
            )
        repaired_duration, repaired_streams, repaired_probe_ok = _run_probe_info(ffprobe, temp_path)
        repaired_scan = _scan_packets(ffprobe, temp_path, {stream[0] for stream in repaired_streams})
        if not repaired_probe_ok:
            raise RepairError("FFprobe reported errors while inspecting the repaired candidate.")
        if repaired_duration is None:
            raise RepairError("Repaired candidate has no valid container duration.")
        if not repaired_scan["scan_ok"]:
            raise RepairError(f"Repaired candidate still has packet scan errors: {repaired_scan['scan_error']}")
        source_signature = sorted((kind, codec) for _, kind, codec in source_streams)
        repaired_signature = sorted((kind, codec) for _, kind, codec in repaired_streams)
        if repaired_signature != source_signature:
            raise RepairError("Repaired candidate does not preserve all readable audio/video streams.")
        source_counts = sorted(
            (kind, codec, source_scan["packet_counts"].get(index, 0))
            for index, kind, codec in source_streams
        )
        repaired_counts = sorted(
            (kind, codec, repaired_scan["packet_counts"].get(index, 0))
            for index, kind, codec in repaired_streams
        )
        if repaired_counts != source_counts:
            raise RepairError("Packet counts changed during remux; refusing to replace the source.")
        final_offset = repaired_duration - repaired_scan["duration_seconds"]
        entry["final_offset_seconds"] = final_offset
        if abs(final_offset) > REPAIR_THRESHOLD_SECONDS:
            raise RepairError(
                f"Repaired duration still differs from the scanned media by {final_offset:+.3f}s "
                f"(allowed ±{REPAIR_THRESHOLD_SECONDS:.1f}s)."
            )
        os.replace(temp_path, repaired_path)
        entry["changed"] = True
        entry["repaired_path"] = str(repaired_path)
        entry["scanned_duration_seconds"] = repaired_scan["duration_seconds"]
        if abs(final_offset) > WARNING_THRESHOLD_SECONDS:
            entry["status"] = "REPAIRED_WARNING"
            entry["message"] = (
                f"Created verified audio/video repair copy. Residual duration offset {final_offset:+.3f}s "
                f"is within the allowed ±{REPAIR_THRESHOLD_SECONDS:.1f}s range."
            )
        else:
            entry["status"] = "REPAIRED"
            entry["message"] = (
                "Created verified audio/video repair copy; original remains untouched. "
                "Non-audio/video streams such as embedded subtitles are omitted from the repair copy."
            )
    except (RepairError, OSError, subprocess.TimeoutExpired, csv.Error) as exc:
        entry["status"] = "FATAL"
        entry["message"] = f"Could not safely repair; original left untouched. {exc}"
    finally:
        temp_path.unlink(missing_ok=True)
    return entry


def _discover_files() -> tuple[list[tuple[Path, str]], list[str], int]:
    files: list[tuple[Path, str]] = []
    missing_categories: list[str] = []
    ignored_count = 0
    for category in MEDIA_CATEGORIES:
        category_root = MEDIA_ROOT / category
        if not category_root.is_dir():
            missing_categories.append(category)
            continue
        for path in category_root.rglob("*"):
            if not path.is_file():
                continue
            if path.suffix.lower() in SUPPORTED_EXTENSIONS:
                files.append((path, category))
            else:
                ignored_count += 1
    files.sort(key=lambda pair: (pair[1], str(pair[0]).casefold()))
    return files, missing_categories, ignored_count


def _write_report(report: dict[str, Any]) -> Path:
    report_root = MEDIA_ROOT / "output" / "repair_reports"
    report_root.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    destination = report_root / f"repair_{timestamp}.json"
    temporary = destination.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, destination)
    return destination


def _write_manifest(results: list[dict[str, Any]], final_status: str) -> Path:
    destination = MEDIA_ROOT / "output" / "repair_manifest.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".json.tmp")
    manifest = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "final_status": final_status,
        "files": results,
    }
    temporary.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, destination)
    return destination


def main() -> int:
    colors_enabled = _enable_ansi_colors()
    print("MIDMOVIEADS — MEDIA REPAIR / PREFLIGHT")
    print(f"Media root: {MEDIA_ROOT}")
    print(f"Repair threshold: offsets over {REPAIR_THRESHOLD_SECONDS:.1f}s are remuxed")
    print(f"Allowed final offset: ±{REPAIR_THRESHOLD_SECONDS:.1f}s")
    print("Original media files stay untouched; verified repair copies are used by scheduling.\n")

    try:
        _write_manifest([], "IN_PROGRESS")
    except OSError as exc:
        print(f"FATAL: Could not mark media preflight as in progress: {exc}")
        return 2

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        print("FATAL: FFmpeg and FFprobe must both be available on PATH.")
        return 2

    files, missing_categories, ignored_count = _discover_files()
    print(f"Media folders checked: {len(MEDIA_CATEGORIES)} ({', '.join(MEDIA_CATEGORIES)})")
    for category in missing_categories:
        print(f"WARNING: Media folder is missing: videos/{category}")
    if ignored_count:
        print(f"Other non-MP4/MKV files ignored: {ignored_count}")
    print(f"Supported media files found: {len(files)}\n")
    if not files:
        print(_color("FINAL STATUS: FATAL — no MP4/MKV media files were found.", "31", colors_enabled))
        empty_report = {
            "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "media_root": str(MEDIA_ROOT),
            "final_status": "FATAL",
            "repair_threshold_seconds": REPAIR_THRESHOLD_SECONDS,
            "allowed_final_offset_seconds": REPAIR_THRESHOLD_SECONDS,
            "media_folders": list(MEDIA_CATEGORIES),
            "missing_categories": missing_categories,
            "supported_files_found": 0,
            "ignored_non_mp4_mkv_files": ignored_count,
            "summary": {"passed": 0, "warnings": 0, "repaired": 0, "fatal": 1},
            "files": [],
        }
        try:
            report_path = _write_report(empty_report)
            manifest_path = _write_manifest([], "FATAL")
            print(f"Report: {report_path}")
            print(f"Manifest: {manifest_path}")
        except OSError as exc:
            print(f"Could not save the fatal preflight report: {exc}")
        return 1

    results: list[dict[str, Any]] = []
    for index, (path, category) in enumerate(files, 1):
        print(f"[{index:>4}/{len(files)}] {category}: {path.name}")
        result = _process_file(ffmpeg, ffprobe, path, category)
        results.append(result)
        offset = result.get("initial_offset_seconds")
        offset_text = f"offset {offset:+.3f}s" if isinstance(offset, (int, float)) else "offset unknown"
        status = result["status"]
        status_color = "32" if status in {"PASS", "REPAIRED"} else "33" if status in {"WARNING", "REPAIRED_WARNING"} else "31" if status == "FATAL" else None
        if status_color:
            status = _color(status, status_color, colors_enabled)
        print(f"       {status} — {offset_text} — {result['message']}")

    fatal_count = sum(item["status"] == "FATAL" for item in results)
    warning_count = sum(item["status"] in {"WARNING", "REPAIRED_WARNING"} for item in results)
    warning_count += len(missing_categories)
    repaired_count = sum(item["changed"] for item in results)
    pass_count = sum(item["status"] == "PASS" for item in results)
    final_status = "FATAL" if fatal_count else "WARNING" if warning_count else "PASS"
    report = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "media_root": str(MEDIA_ROOT),
        "final_status": final_status,
        "repair_threshold_seconds": REPAIR_THRESHOLD_SECONDS,
        "allowed_final_offset_seconds": REPAIR_THRESHOLD_SECONDS,
        "media_folders": list(MEDIA_CATEGORIES),
        "missing_categories": missing_categories,
        "supported_files_found": len(files),
        "ignored_non_mp4_mkv_files": ignored_count,
        "summary": {
            "passed": pass_count,
            "warnings": warning_count,
            "repaired": repaired_count,
            "fatal": fatal_count,
        },
        "files": results,
    }
    try:
        report_path = _write_report(report)
        _write_manifest(results, final_status)
    except OSError as exc:
        print(f"\nFATAL: Could not save the repair report: {exc}")
        return 2

    print("\nSUMMARY")
    print(f"  Files checked : {len(files)}")
    print(f"  Passed        : {pass_count}")
    print(f"  Warnings      : {warning_count}")
    print(f"  Repaired      : {repaired_count}")
    print(f"  Fatal         : {fatal_count}")
    print(f"  Report        : {report_path}")
    if fatal_count:
        print(_color("FINAL STATUS: FATAL — resolve failed media before scheduling.", "31", colors_enabled))
        return 1
    if warning_count:
        print(_color("FINAL STATUS: WARNING — all files are usable; review offsets in the report.", "33", colors_enabled))
        return 0
    print(_color("FINAL STATUS: PASS — media preflight completed successfully.", "32", colors_enabled))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\nInterrupted. Any source file not already verified remains unchanged.")
        raise SystemExit(130)
