# AspectForge

A dark-themed FFmpeg front-end for correcting stretched or squeezed video — in batch, with chapter tools.

AspectForge fixes videos that display with the wrong aspect ratio. It can rewrite the container's aspect-ratio metadata (instant and lossless) or rebuild the frame with FFmpeg (pad with black bars, crop the edges, or stretch the pixels). It processes whole folders at once, previews first frames and chapter lists, and includes chapter inspection and stripping tools — all behind a keyboard-friendly desktop interface.

> Single-file Python app. No build step, no packaging required — just run `aspectforge.py`.

## Features

- **Two repair strategies.** A fast metadata fix that rewrites the DAR/SAR tag with no re-encode (instant, lossless), or a full re-encode that rebuilds the frame by padding, cropping, or stretching.
- **Batch processing.** Queue many files (or a whole folder) and fix them in one run, with per-file and duration-weighted overall progress.
- **Ratio detection.** Read a file's true pixel ratio and snap it to the nearest standard ratio, or type a custom one (`16:9`, `1.778`, `2.35/1`).
- **Codec control & upscaling.** Choose the output codec (software H.264/H.265 or common GPU encoders) and optionally upscale to 720p–2160p or 2× while preserving the corrected ratio.
- **Chapter tools.** List, preview (seekable via `ffplay`), and strip chapter markers; strip chapters only with a fast stream copy.
- **Quality of life.** Drag-and-drop loading, first-frame thumbnails, live output-size estimates, sortable queue and chapter lists, MP4 conversion, output-folder selection, persistent settings, and keyboard shortcuts.
- **Cross-platform.** Runs on Windows, macOS, and Linux. Tool discovery checks the script directory, `PATH`, PyInstaller bundles, and (on Windows) the App Paths registry.

## Requirements

- **Python 3.10 or newer** (uses the standard-library `tkinter`, which ships with most Python installations).
- **FFmpeg and FFprobe** on your `PATH`, or placed beside `aspectforge.py`. `ffplay` (also part of FFmpeg) enables in-app chapter playback.
- **Optional:** [`tkinterdnd2`](https://pypi.org/project/tkinterdnd2/) for drag-and-drop file loading.

Installing FFmpeg:

- **Windows:** `winget install Gyan.FFmpeg` (or download from [ffmpeg.org](https://ffmpeg.org/download.html))
- **macOS:** `brew install ffmpeg`
- **Linux (Debian/Ubuntu):** `sudo apt install ffmpeg`

## Getting started

```bash
git clone https://github.com/<your-username>/aspectforge.git
cd aspectforge

# optional: drag-and-drop support
pip install -r requirements.txt

python aspectforge.py
```

If FFmpeg or FFprobe can't be found, AspectForge tells you at launch instead of failing mid-job.

## Usage

1. **Add videos** — `File > Add Files`, the `+ Add` button, `Ctrl+O`, drag-and-drop, or add an entire folder.
2. **Choose a target ratio** — pick a preset, type a custom ratio, or press **Detect** to read the selected file's real pixel ratio.
3. **Pick a mode** (see below).
4. **Run** (`Ctrl+R` or the Run button) and watch per-file and overall progress.

### Modes

| Mode | What it does | Re-encode? |
| --- | --- | --- |
| Fast metadata fix | Rewrites the DAR/SAR tag in the container. Fixes the *declared* ratio only. | No — instant, lossless |
| Pad with black bars | Adds bars to reach the target ratio; no picture is lost. | Yes |
| Crop edges | Trims edges to reach the target ratio; some picture is lost. | Yes |
| Stretch pixels | Scales pixels non-uniformly; use only to undo a previous bad stretch. | Yes |

For re-encode modes, **CRF** controls quality (lower = better and larger; 23 is a sensible default) and the **speed preset** trades encode time for file size.

### Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| `Ctrl+O` | Add files |
| `Ctrl+R` | Run / fix |
| `Esc` | Cancel the current job |
| `Ctrl+L` | Clear the log |

Double-click a finished file to open it; double-click a chapter to play it; right-click a file or chapter for more actions. A full guide is built in under **Help > User Guide**.

## How it works

AspectForge probes each file with `ffprobe` to read its real resolution, pixel aspect ratio, codec, frame rate, audio streams, and chapters. The metadata fix simply rewrites the aspect tag in the container. Re-encode modes build an FFmpeg filter chain to pad, crop, or scale to the target ratio (keeping dimensions even for codec compatibility), then run FFmpeg while parsing its progress output to drive the progress bars. All work happens on a background thread so the UI stays responsive, and cancelling cleanly terminates the FFmpeg process (including its process group on POSIX).

## Project layout

```
aspectforge.py     The application (single file)
requirements.txt   Optional drag-and-drop dependency
CHANGELOG.md       Release history
LICENSE            MIT
archive/           Earlier development versions (not part of the app)
```

## License

Released under the [MIT License](LICENSE).

## Acknowledgements

Built on [FFmpeg](https://ffmpeg.org/), the engine doing all the heavy lifting.
