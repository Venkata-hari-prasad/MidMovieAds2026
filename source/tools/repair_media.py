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
REPAIR_THRESHOLD_SECONDS = 2.0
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
    span = max(ends) - min(starts) if starts and ends else None
    if span is not None and (not math.isfinite(span) or span <= 0):
        span = None
    if not counts or span is None:
        stderr = stderr or "FFprobe found no readable audio/video packets."
    return {
        "duration_seconds": span,
        "packet_counts": counts,
        # FFprobe can emit codec/container errors while still exiting with status 0.
        # Treat any error-level stderr as an incomplete/unsafe packet walk.
        "scan_ok": return_code == 0 and bad_rows == 0 and not stderr,
        "scan_error": stderr or (f"{bad_rows} packet rows were malformed." if bad_rows else None),
        "packet_rows_malformed": bad_rows,
    }


def _repair_destination(path: Path, category: str) -> Path:
    source_id = hashlib.sha256(str(path.resolve()).casefold().encode("utf-8")).hexdigest()[:20]
    return MEDIA_ROOT / "output" / "repaired" / category / f"{source_id}{path.suffix.lower()}"


def _scan_file(ffprobe: str, path: Path, category: str) -> tuple[dict[str, Any], list[tuple[int, str, str]], dict[str, Any] | None]:
    entry: dict[str, Any] = {
        "category": category,
        "path": str(path),
        "status": "SCANNED",
        "reported_duration_seconds": None,
        "scanned_duration_seconds": None,
        "initial_offset_seconds": None,
        "final_offset_seconds": None,
        "changed": False,
        "flagged": False,
        "message": "",
    }
    try:
        source_stat = path.stat()
        entry["source_size_bytes"] = source_stat.st_size
        entry["source_mtime_ns"] = source_stat.st_mtime_ns
    except OSError as exc:
        entry["message"] = f"Could not read source file metadata: {exc}"
        entry.update(status="FATAL", flagged=True, scan_error=entry["message"])
        return entry, [], None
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
        entry["scan_error"] = source_scan["scan_error"]
        entry["packet_scan_ok"] = source_scan["scan_ok"]
    except (RepairError, OSError, subprocess.TimeoutExpired, csv.Error) as exc:
        source_scan = None
        entry["message"] = "; ".join(part for part in (entry["message"], str(exc)) if part)

    if reported_duration is not None and source_scan is not None and source_scan["duration_seconds"] is not None:
        offset = reported_duration - source_scan["duration_seconds"]
        entry["initial_offset_seconds"] = offset
        entry["flagged"] = abs(offset) > REPAIR_THRESHOLD_SECONDS or not source_scan["scan_ok"] or not source_probe_ok
    else:
        offset = None
        entry["flagged"] = True
    entry["probe_ok"] = source_probe_ok
    if not entry["flagged"]:
        entry["status"] = "WARNING" if abs(offset or 0.0) > WARNING_THRESHOLD_SECONDS else "PASS"
        entry["final_offset_seconds"] = offset
        entry["canonical_duration_seconds"] = source_scan["duration_seconds"] if source_scan else None
        entry["message"] = "Container duration is within the 2.000s allowance; packet walk completed." if source_scan and source_scan["scan_ok"] else "Container and packet scan require review."
    elif not entry["message"]:
        entry["message"] = "Flagged: packet walk reported errors." if source_scan and not source_scan["scan_ok"] else "Flagged: duration offset exceeds 2.000s."
    return entry, source_streams, source_scan


def _run_candidate_probe(ffprobe: str, path: Path) -> tuple[float, list[tuple[int, str, str]], dict[str, Any]]:
    duration, streams, probe_ok = _run_probe_info(ffprobe, path)
    if not probe_ok or duration is None:
        raise RepairError("Candidate FFprobe validation failed or returned no container duration.")
    scan = _scan_packets(ffprobe, path, {stream[0] for stream in streams})
    if not scan["scan_ok"] or scan["duration_seconds"] is None:
        raise RepairError(f"Candidate packet walk is not clean: {scan['scan_error'] or 'unknown scan error'}")
    if abs(duration - scan["duration_seconds"]) > REPAIR_THRESHOLD_SECONDS:
        raise RepairError(f"Candidate container offset remains {duration - scan['duration_seconds']:+.3f}s.")
    return duration, streams, scan


def _decode_validate(ffmpeg: str, path: Path) -> None:
    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-xerror", "-i", str(path),
         "-map", "0:v?", "-map", "0:a?", "-f", "null", "-"],
        capture_output=True, text=True, check=False, timeout=6 * 60 * 60,
    )
    if result.returncode != 0:
        raise RepairError(f"Full candidate decode validation failed: {(result.stderr or result.stdout).strip()}")


def _remux(ffmpeg: str, source: Path, temporary_output: Path, *, salvage_seconds: float | None = None) -> None:
    command = [ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error"]
    if salvage_seconds is not None:
        command.extend(["-fflags", "+discardcorrupt", "-err_detect", "ignore_err"])
    else:
        command.append("-xerror")
    command.extend(["-i", str(source)])
    if salvage_seconds is not None:
        command.extend(["-t", f"{salvage_seconds:.6f}"])
    command.extend(["-map", "0:v?", "-map", "0:a?", "-c", "copy", "-map_metadata", "0", "-map_chapters", "0"])
    if source.suffix.lower() == ".mp4":
        command.extend(["-movflags", "+faststart"])
    command.extend(["-n", str(temporary_output)])
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=6 * 60 * 60)
    if result.returncode != 0:
        raise RepairError(f"FFmpeg {'salvage' if salvage_seconds is not None else 'remux'} failed: {(result.stderr or result.stdout).strip()}")
    if not temporary_output.is_file() or temporary_output.stat().st_size == 0:
        raise RepairError("FFmpeg did not produce a non-empty candidate.")


def _repair_file(
    ffmpeg: str, ffprobe: str, entry: dict[str, Any],
    source_streams: list[tuple[int, str, str]], source_scan: dict[str, Any] | None,
) -> dict[str, Any]:
    path = Path(entry["path"])
    if not entry.get("flagged"):
        return entry
    if source_scan is None or source_scan.get("duration_seconds") is None or not source_streams:
        entry.update(status="FATAL", message="No usable packet span or A/V stream inventory; original left untouched.")
        return entry
    repaired_path = _repair_destination(path, entry["category"])
    temp_path = repaired_path.with_name(f".{repaired_path.stem}.repair-{uuid.uuid4().hex}{repaired_path.suffix}")
    try:
        repaired_path.parent.mkdir(parents=True, exist_ok=True)
        salvage = not source_scan["scan_ok"]
        if salvage:
            _remux(ffmpeg, path, temp_path, salvage_seconds=source_scan["duration_seconds"])
        else:
            _remux(ffmpeg, path, temp_path)
        repaired_duration, repaired_streams, repaired_scan = _run_candidate_probe(ffprobe, temp_path)
        _decode_validate(ffmpeg, temp_path)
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
        if not salvage and repaired_counts != source_counts:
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
        entry["canonical_duration_seconds"] = repaired_scan["duration_seconds"]
        if salvage:
            reported = entry.get("reported_duration_seconds")
            lost = max(0.0, float(reported) - repaired_scan["duration_seconds"]) if reported is not None else None
            entry["salvage_loss_seconds"] = lost
            entry["status"] = "SALVAGED_WARNING"
            entry["message"] = (
                "Created and verified a readable prefix copy; original remains untouched. "
                f"Estimated tail removed: {lost:.3f}s." if lost is not None else
                "Created and verified a readable prefix copy; original remains untouched. Tail loss is unknown."
            )
            return entry
        if abs(final_offset) > WARNING_THRESHOLD_SECONDS:
            entry["status"] = "REPAIRED_WARNING"
            entry["message"] = (
                f"Created verified audio/video repair copy. Residual duration offset {final_offset:+.3f}s "
                f"is within the allowed ±{REPAIR_THRESHOLD_SECONDS:.1f}s range."
            )
        else:
            entry["status"] = "REPAIRED"
            entry["message"] = "Created verified audio/video repair copy; original remains untouched. Non-A/V streams are omitted."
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
    print(f"Flag threshold: absolute container/packet-span difference over {REPAIR_THRESHOLD_SECONDS:.1f}s")
    print(f"Allowed duration difference: ±{REPAIR_THRESHOLD_SECONDS:.1f}s")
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
    scan_details: list[tuple[list[tuple[int, str, str]], dict[str, Any] | None]] = []
    for index, (path, category) in enumerate(files, 1):
        print(f"Scanning [{index:>4}/{len(files)}] {category}: {path.name}")
        result, streams, scan = _scan_file(ffprobe, path, category)
        results.append(result)
        scan_details.append((streams, scan))
        if result.get("flagged"):
            scan_status = _color("FLAGGED", "31", colors_enabled)
        elif result["status"] == "WARNING":
            scan_status = _color("WARNING", "33", colors_enabled)
        else:
            scan_status = _color("PASS", "32", colors_enabled)
        offset = result.get("initial_offset_seconds")
        shown_offset = f"{offset:+.3f}s" if isinstance(offset, (int, float)) else "unknown"
        print(f"       {scan_status} — offset {shown_offset}")

    flagged_indices = [i for i, item in enumerate(results) if item.get("flagged")]
    print("\nFLAGGED MEDIA")
    if flagged_indices:
        print(f"{'#':>3}  {'Media file':<52} {'Container':>12} {'Packet span':>12} {'Offset':>12}  Finding")
        print("-" * 115)
        for number, i in enumerate(flagged_indices, 1):
            item = results[i]
            name = Path(item["path"]).name
            shown_name = name if len(name) <= 52 else name[:49] + "..."
            reported = item.get("reported_duration_seconds")
            scanned = item.get("scanned_duration_seconds")
            offset = item.get("initial_offset_seconds")
            direction = ("container longer" if offset is not None and offset > 0 else
                         "container shorter" if offset is not None else "offset unknown")
            source_scan = scan_details[i][1]
            scan_failed = source_scan is None or not source_scan.get("scan_ok", False)
            finding = f"{direction}; scan error" if scan_failed or not item.get("probe_ok") else direction
            reported_text = f"{reported:.3f}s" if isinstance(reported, (int, float)) else "unknown"
            scanned_text = f"{scanned:.3f}s" if isinstance(scanned, (int, float)) else "unknown"
            print(f"{number:>3}  {shown_name:<52} {reported_text:>12} "
                  f"{scanned_text:>12} "
                  f"{f'{offset:+.3f}s' if offset is not None else 'unknown':>12}  {finding}")
        print(f"\nFlagged files: {len(flagged_indices)}")
        answer = input("Repair all flagged files now? (y/n): ").strip().casefold()
        if answer in {"y", "yes"}:
            for i in flagged_indices:
                streams, scan = scan_details[i]
                results[i] = _repair_file(ffmpeg, ffprobe, results[i], streams, scan)
                status = results[i]["status"]
                code = "32" if status in {"REPAIRED", "REPAIRED_WARNING", "SALVAGED_WARNING"} else "31"
                print(f"  {_color(status, code, colors_enabled)} — {Path(results[i]['path']).name} — {results[i]['message']}")
        else:
            for i in flagged_indices:
                results[i]["status"] = "NEEDS_REPAIR"
                results[i]["message"] = "Flagged during scan; repair declined. Scheduling remains blocked until repaired."
    else:
        print("None. Every file is within the ±2.000s limit and packet walks completed.")

    fatal_count = sum(item["status"] == "FATAL" for item in results)
    unresolved_count = sum(item["status"] == "NEEDS_REPAIR" for item in results)
    warning_count = sum(item["status"] in {"WARNING", "REPAIRED_WARNING", "SALVAGED_WARNING"} for item in results)
    warning_count += len(missing_categories)
    repaired_count = sum(item["changed"] for item in results)
    pass_count = sum(item["status"] in {"PASS", "REPAIRED"} for item in results)
    final_status = "FATAL" if fatal_count else "NEEDS_REPAIR" if unresolved_count else "WARNING" if warning_count else "PASS"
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
            "flagged": len(flagged_indices),
            "unresolved": unresolved_count,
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
    print(f"  Flagged       : {len(flagged_indices)}")
    print(f"  Report        : {report_path}")
    if fatal_count:
        print(_color("FINAL STATUS: FATAL — resolve failed media before scheduling.", "31", colors_enabled))
        return 1
    if unresolved_count:
        print(_color("FINAL STATUS: NEEDS REPAIR — scheduling is blocked until flagged media are repaired.", "31", colors_enabled))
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
