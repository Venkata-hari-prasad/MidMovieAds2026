# MidMovieAds2026

Modular media discovery and broadcast timeline simulation for MidMovieAds-2026.

Current simulated inventory is stored in `source/test_data/media_inventory.json`. Choose `json` for simulated media metadata or `filesystem` for real files under the project-root `videos/` folder. Both modes use the same validators and then generate the timeline. Filesystem discovery reads durations with FFprobe, which must be available on `PATH`.

```powershell
python source/main.py --mode json
python source/main.py --mode filesystem
```

After a timeline has been generated and its referenced media files exist, render it into individual, serial-prefixed clips for VMix with:

```powershell
python source/rendering/ffmpeg_engine.py
```

The operator workflow is `SCHEDULE.bat` (Step 1), `VIDEOS.bat` (Step 2), then
`RUN.bat` (Step 3). Step 2 saves a sidecar render manifest with measured clip
durations under `videos/output/render_manifests/`; the corresponding
`videos/output/renders/<timeline>_rendered/` folder contains video clips only,
ready to select in vMix. Step 3 confirms the local system time and adjusts that
rendered folder in place. Early starts receive a generated black lead-in; late
starts remove elapsed clips and trim the first partial clip using actual
rendered durations. Step 3 updates the sidecar manifest and refuses to adjust
the same render twice. It warns and asks for confirmation when more than half
the schedule has elapsed, and stops when more than three quarters has elapsed.

The renderer uses the latest saved timeline by default. Pass `--timeline <path>` to choose one explicitly. Outputs are placed in a new folder under `videos/output/renders/`; source streams are copied without re-encoding, while timeline black intervals are generated as 1080p, 30 fps, silent MP4 clips.

For movie-and-ad-only testing, `source/config/settings.json` currently has all three `schedule_toggles` set to `false`. This skips the morning block, movie-gap song filler, and broadcast-ending song filler so a simulation can start at 09:00 with explicit empty gaps. Set the switches to `true` to restore those schedule blocks; when an individual switch is omitted, the application treats it as enabled.

To recover the expected media item and source seek position for the current
local system time, run the standalone recovery tool. It reads the newest saved
timeline directly and does not start the main application:

```powershell
python source/tools/recover.py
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
