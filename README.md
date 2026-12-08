# MidMovieAds2026

Modular media discovery and broadcast timeline simulation for MidMovieAds-2026.

Current simulated inventory is stored in `source/test_data/media_inventory.json`. Choose `json` for simulated media metadata or `filesystem` for real files under the project-root `videos/` folder. Both modes use the same validators and then generate the timeline. Filesystem discovery reads durations with FFprobe, which must be available on `PATH`. Run `11_REPAIR.bat` before filesystem scheduling; it also checks that media has not changed since preflight.

```powershell
python source/main.py --mode json
python source/main.py --mode filesystem
```

After a timeline has been generated and its referenced media files exist, render it into individual, serial-prefixed clips for VMix with:

```powershell
python source/rendering/ffmpeg_engine.py
```

The operator workflow is `11_REPAIR.bat` (Step 1), `22_SCHEDULE.bat` (Step 2),
`33_RENDER.bat` (Step 3), then `44_RUN.bat` (Step 4). Step 1 scans MP4/MKV files in
all five media folders, compares container duration with a full packet scan,
and attempts a stream-copy remux when the offset exceeds one second. It keeps
originals untouched and writes verified repair copies under
`videos/output/repaired/`; filesystem scheduling uses those copies. A fatal
preflight blocks filesystem scheduling until the media is fixed and `11_REPAIR.bat`
passes. If media files are added or changed after preflight, scheduling asks you
to run `11_REPAIR.bat` again. JSON reports are saved under
`videos/output/repair_reports/`. Step 3 saves a sidecar render manifest with measured clip
durations under `videos/output/render_manifests/`; the corresponding
`videos/output/renders/<timeline>_rendered/` folder contains video clips only,
ready to select in vMix. Step 4 reads and displays the computer's local system
time for confirmation, then adjusts that rendered folder in place. Early starts
use verified H.264 black lead-in assets from `source/assets/black_lead_ins/`;
all nine expected assets must be present and valid. Step 4 selects the fewest
clips that place the lead-in within ±10 seconds of the required offset, and names them with a `0000_` prefix so they
sort before the program clips. Late starts remove elapsed clips and trim the
first partial clip using actual rendered durations. Step 4 updates the sidecar manifest and refuses to adjust
the same render twice. It warns and asks for confirmation when more than half
the schedule has elapsed, and stops when more than three quarters has elapsed.

The renderer uses the latest saved timeline by default. Pass `--timeline <path>` to choose one explicitly. Outputs are placed in a new folder under `videos/output/renders/`; source streams are copied without re-encoding, while timeline black intervals are generated as 1080p, 30 fps, silent MP4 clips.

For movie-and-ad-only testing, `source/config/settings.json` currently has all three `schedule_toggles` set to `false`. This skips the morning block, movie-gap song filler, and broadcast-ending song filler so a simulation can start at 09:00 with explicit empty gaps. Set the switches to `true` to restore those schedule blocks; when an individual switch is omitted, the application treats it as enabled.

To recover the expected media item and source seek position for the current
local system time, run `99_HELP.bat`. It reads the newest saved timeline directly
and does not start the main application. Step 4 (`44_RUN.bat`) adjusts the rendered
playlist to the actual start time:

```bat
99_HELP.bat
```

To inspect a particular timeline instead of the newest one:

```powershell
python source/tools/recover.py --timeline videos/output/timelines/timeline_YYYYMMDD_HHMMSS.json
```

## Offline license activation

Install the signature-verification dependency before running either main workflow:

```powershell
python -m pip install -r requirements.txt
```

On first run, the scheduler or renderer stops before processing and displays a
64-character machine fingerprint. Send that fingerprint to the license issuer.
The issuer creates a signed license file with:

```powershell
python source/security/license_issuer.py --fingerprint <64-character-fingerprint> --output operator_license.txt
```

Copy the issued file to `source/license.txt`. Both the scheduler and renderer
verify the signature and machine fingerprint at startup. The signing private
key is stored outside the repository under the issuer's local user profile;
back it up securely because licenses cannot be issued if it is lost. Only the
public verification key is included in the project.
