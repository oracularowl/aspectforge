"""
AspectForge
===========
A dark-themed FFmpeg front-end for correcting stretched or squeezed video.

AspectForge fixes videos that display with the wrong aspect ratio, either by
rewriting the container's aspect-ratio metadata (instant and lossless) or by
rebuilding the frame with FFmpeg (pad with black bars, crop the edges, or
stretch the pixels). It processes whole batches at once, previews first frames
and chapters, and includes chapter inspection and stripping tools, all behind a
dark, keyboard-friendly Tkinter interface.

Requires : Python 3.10+, plus FFmpeg and FFprobe on PATH or beside this script.
Optional : ffplay (ships with FFmpeg) for chapter playback;
           tkinterdnd2 (pip install tkinterdnd2) for drag-and-drop file loading.

See CHANGELOG.md for the full release history and README.md for usage.
"""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
import tkinter as tk

if sys.platform.startswith("win"):
    import winreg

# ---------------------------------------------------------------------------
# Optional drag-and-drop support
# ---------------------------------------------------------------------------
try:
    from tkinterdnd2 import DND_FILES, TkinterDnD  # type: ignore[import]
    _DND_AVAILABLE = True
except ImportError:
    _DND_AVAILABLE = False

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
APP_NAME = "AspectForge"
APP_VERSION = "1.0.0"
APP_TITLE = f"{APP_NAME} v{APP_VERSION}"

CREATE_NO_WINDOW = 0x08000000 if sys.platform.startswith("win") else 0

PREFS_PATH = Path.home() / ".aspectforge_prefs.json"

VIDEO_EXTENSIONS = {
    ".3g2", ".3gp", ".asf", ".avi", ".divx", ".dv", ".f4v", ".flv", ".m2ts",
    ".m4v", ".mkv", ".mov", ".mp4", ".mpeg", ".mpg", ".mts", ".ogm", ".ogv",
    ".rm", ".rmvb", ".ts", ".vob", ".webm", ".wmv",
}

ASPECT_PRESETS = {
    "16:9 widescreen": "16:9",
    "4:3 standard": "4:3",
    "1:1 square": "1:1",
    "21:9 cinema": "21:9",
    "2.39:1 scope": "239:100",
    "9:16 vertical": "9:16",
    "Custom": "",
}

# Standard ratios used by the "Detect" snapping feature.
COMMON_RATIOS: list[tuple[Fraction, str]] = [
    (Fraction(16, 9), "16:9"),
    (Fraction(4, 3), "4:3"),
    (Fraction(1, 1), "1:1"),
    (Fraction(21, 9), "21:9"),
    (Fraction(239, 100), "239:100"),
    (Fraction(9, 16), "9:16"),
    (Fraction(3, 2), "3:2"),
    (Fraction(5, 4), "5:4"),
    (Fraction(2, 1), "2:1"),
]

MODE_LABELS = {
    "metadata": "Fast metadata fix (no re-encode)",
    "pad":      "Re-encode — pad with black bars",
    "crop":     "Re-encode — crop edges",
    "stretch":  "Re-encode — stretch pixels",
}

MODE_TIPS = {
    "metadata": "Rewrites only the DAR/SAR tag in the container. Instant, lossless. Won't fix actual pixel distortion.",
    "pad":      "Adds black bars to fill the target ratio. No pixels are cropped. Best for letterbox/pillarbox.",
    "crop":     "Cuts edges to reach the target ratio. You lose some picture area.",
    "stretch":  "Scales pixels non-uniformly to fill the frame. Use only to undo a previous bad stretch.",
}

METADATA_TARGET_LABELS = {
    "dar": "Fix DAR (display aspect ratio)",
    "sar": "Fix SAR (sample aspect ratio — H.264/HEVC only)",
}

VIDEO_CODEC_LABELS = {
    "auto_h264": "Auto H.264 / libx264",
    "libx264": "H.264 / libx264",
    "libx265": "H.265 / libx265",
    "h264_nvenc": "H.264 NVIDIA NVENC",
    "hevc_nvenc": "H.265 NVIDIA NVENC",
    "h264_qsv": "H.264 Intel QSV",
    "hevc_qsv": "H.265 Intel QSV",
    "h264_amf": "H.264 AMD AMF",
    "hevc_amf": "H.265 AMD AMF",
}

UPSCALE_LABELS = {
    "none": "No upscale",
    "720p": "Upscale to 720p",
    "1080p": "Upscale to 1080p",
    "1440p": "Upscale to 1440p",
    "2160p": "Upscale to 2160p / 4K",
    "2x": "Upscale 2x",
}

FILE_TREE_HEADINGS = {
    "file": "File",
    "resolution": "Resolution",
    "codec": "Codec",
    "duration": "Duration",
    "chapters": "Chapters",
    "status": "Status",
}

CHAPTER_TREE_HEADINGS = {
    "idx": "#",
    "title": "Title",
    "start": "Start",
    "end": "End",
    "duration": "Length",
}


def choice_key(value: str, choices: dict[str, str], default: str) -> str:
    if value in choices:
        return value
    for key, label in choices.items():
        if value == label:
            return key
    return default


def choice_label(value: str, choices: dict[str, str], default: str) -> str:
    return choices.get(choice_key(value, choices, default), choices[default])

# ---------------------------------------------------------------------------
# Dark colour palette
# ---------------------------------------------------------------------------
C = {
    "bg":        "#1a1b1e",
    "surface":   "#25262b",
    "surface2":  "#2c2e33",
    "border":    "#373a40",
    "accent":    "#5c7cfa",
    "accent_dk": "#4263eb",
    "success":   "#37b24d",
    "warning":   "#f59f00",
    "error":     "#f03e3e",
    "fg":        "#c1c2c5",
    "fg_dim":    "#6b7280",
    "fg_bright": "#e9ecef",
    "thumb_bg":  "#141517",
    "row_even":  "#25262b",
    "row_odd":   "#212226",
    "row_done":  "#1e2a20",
    "row_error": "#2a1e1e",
}


# ---------------------------------------------------------------------------
# Preferences (last directory, last settings, geometry, etc.)
# ---------------------------------------------------------------------------
def load_prefs() -> dict:
    try:
        return json.loads(PREFS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_prefs(prefs: dict) -> None:
    try:
        PREFS_PATH.write_text(json.dumps(prefs, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# FFmpeg / FFprobe discovery
# ---------------------------------------------------------------------------
def _find_tool_windows(name: str) -> str | None:
    """Check Windows App Paths registry for ffmpeg/ffprobe installed via winget."""
    if not sys.platform.startswith("win"):
        return None
    try:
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                             rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}.exe")
        value, _ = winreg.QueryValueEx(key, "")
        winreg.CloseKey(key)
        return value if Path(value).exists() else None
    except Exception:
        return None


def bundled_tool_name(name: str) -> str:
    suffix = ".exe" if sys.platform.startswith("win") else ""
    base_dir = Path(
        getattr(sys, "_MEIPASS",
                Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).parent)
    )
    bundled = base_dir / f"{name}{suffix}"
    if bundled.exists():
        return str(bundled)
    which = shutil.which(name)
    if which:
        return which
    registry = _find_tool_windows(name)
    if registry:
        return registry
    return f"{name}{suffix}"


FFMPEG  = bundled_tool_name("ffmpeg")
FFPROBE = bundled_tool_name("ffprobe")
FFPLAY  = bundled_tool_name("ffplay")  # optional; used for chapter playback


def _tool_exists(path: str) -> bool:
    return bool(shutil.which(path)) or Path(path).exists()


# ---------------------------------------------------------------------------
# Subprocess helpers
# ---------------------------------------------------------------------------
def run_hidden(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=CREATE_NO_WINDOW,
    )


def kill_process(proc: subprocess.Popen) -> None:  # type: ignore[type-arg]
    """Terminate process; on POSIX, kill the whole process group."""
    try:
        if sys.platform != "win32":
            import signal as _signal
            os.killpg(os.getpgid(proc.pid), _signal.SIGTERM)
        else:
            proc.terminate()
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass


def open_in_os(path: Path) -> None:
    """Open a file or folder with the OS default handler."""
    try:
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception:
        pass


def reveal_in_os(path: Path) -> None:
    """Reveal a file in the system file manager (selecting it where supported)."""
    try:
        if sys.platform.startswith("win"):
            subprocess.Popen(["explorer", "/select,", str(path)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(path)])
        else:
            open_in_os(path.parent)
    except Exception:
        open_in_os(path.parent)


def play_media(path: Path, start: float | None = None,
               duration: float | None = None, cap: bool = True) -> bool:
    """Play a file, optionally seeking to `start`.

    Uses ffplay (ships with FFmpeg) when available, which can seek to a chapter
    start. The ffplay window is seekable: click to jump, or use the arrow keys
    (←/→ = ±10s, ↑/↓ = ±1min).

    When `cap` is True the clip is limited to `duration` (a quick chapter
    preview). When `cap` is False, playback runs to the end of the file from
    `start`, so the whole remainder can be scrubbed.

    Returns True if ffplay was launched, False if it fell back to opening the
    file in the OS default player (which cannot seek to a timestamp).
    """
    if _tool_exists(FFPLAY):
        # -seek_interval makes click-to-seek snappier on long files.
        cmd = [FFPLAY, "-hide_banner", "-autoexit", "-seek_interval", "5",
               "-window_title", path.name]
        if start and start > 0:
            cmd += ["-ss", f"{start:.3f}"]
        if cap and duration and duration > 0:
            cmd += ["-t", f"{duration:.3f}"]
        cmd += [str(path)]
        try:
            subprocess.Popen(cmd, creationflags=CREATE_NO_WINDOW)
            return True
        except Exception:
            pass
    open_in_os(path)
    return False


# ---------------------------------------------------------------------------
# Help text (shown in-app and exportable to a file)
# ---------------------------------------------------------------------------
HELP_TEXT = f"""{APP_NAME} v{APP_VERSION} — User Guide
{'=' * 60}

WHAT THIS TOOL DOES
    Corrects videos that look stretched or squeezed, either by rewriting the
    aspect-ratio metadata (instant, lossless) or by rebuilding the frame with
    FFmpeg (pad / crop / stretch). It also batch-processes many files at once
    and can strip chapter markers.

QUICK START
    1. Add one or more video files (File > Add Files, the "+ Add" button,
       Ctrl+O, or drag-and-drop if tkinterdnd2 is installed).
    2. Pick a Target ratio, or type a Custom ratio (e.g. 16:9, 1.778, 2.35/1),
       or press "Detect" to read the selected file's real pixel ratio.
    3. Choose a Mode (see below).
    4. Press Run (Ctrl+R or the big button). Watch progress and the log.

MODES
    Fast metadata fix (no re-encode)
        Rewrites only the DAR/SAR tag in the container. Instant and lossless.
        Won't fix genuine pixel distortion — only the declared ratio.
        Metadata target:
            DAR — display aspect ratio (works for any codec).
            SAR — sample aspect ratio (H.264 / HEVC only).
    Re-encode — pad with black bars
        Adds bars to reach the target ratio; no picture is cropped.
    Re-encode — crop edges
        Cuts edges to reach the target ratio; you lose some picture area.
    Re-encode — stretch pixels
        Scales pixels non-uniformly. Use only to undo a previous bad stretch.

RE-ENCODE QUALITY
    CRF   — lower = better quality and bigger file. 18 ≈ near-lossless,
            23 is the default, 28 is acceptable for the web.
    Speed — slower presets make smaller files at the same quality.

RESCAN
    Re-run probing on files after they change on disk, or to retry a failed
    probe. Use File > Rescan All / Rescan Selected, the right-click menu, or the
    "Rescan" button (rescans the selection, or everything if nothing is selected).
    The file list also shows a Chapters column with each file's chapter count.

CHAPTERS
    The CHAPTERS panel lists chapters in the selected file.
    - Select a chapter and press "▶ Play selected chapter" (or double-click it)
      for a capped preview that uses ffplay seeked to the chapter start.
    - Right-click a chapter for "Play chapter (preview)", "Play from chapter
      (seekable)", or "Copy chapter start time".
    - The ffplay window is seekable: click anywhere to jump, or use the arrow
      keys (←/→ = ±10s, ↑/↓ = ±1min). "Play from chapter (seekable)" plays the
      whole remainder so you can scrub past the chapter end.
    - "Strip chapters from output" removes chapter markers while still fixing
      aspect.
    - "Strip chapters only (no aspect change)" copies streams and removes
      chapters only — very fast, no quality loss. Aspect controls are ignored.

OUTPUT
    Leave the Output Folder blank to save beside each source file, or choose a
    folder. Tick "Convert output to MP4" for maximum compatibility. After a
    batch, use "Open Output Folder", or double-click / right-click a finished
    file to open or reveal it.

KEYBOARD SHORTCUTS
    Ctrl+O   Add files
    Ctrl+R   Run / fix
    Esc      Cancel the current job
    Ctrl+L   Clear the log

REQUIREMENTS
    FFmpeg and FFprobe must be on your PATH or beside this program.
    ffplay (bundled with FFmpeg) enables chapter playback.
"""


# ---------------------------------------------------------------------------
# Utility
# ---------------------------------------------------------------------------
def even(value: float) -> int:
    number = max(2, int(round(value)))
    return number if number % 2 == 0 else number - 1


def parse_ratio(text: str) -> Fraction:
    cleaned = text.strip().lower().replace(" ", "")
    if not cleaned:
        raise ValueError("Enter an aspect ratio (e.g. 16:9 or 1.778).")
    if ":" in cleaned:
        left, right = cleaned.split(":", 1)
        return Fraction(float(left) / float(right)).limit_denominator(1000)
    if "/" in cleaned:
        left, right = cleaned.split("/", 1)
        return Fraction(float(left) / float(right)).limit_denominator(1000)
    return Fraction(float(cleaned)).limit_denominator(1000)


def ratio_for_ffmpeg(ratio: Fraction) -> str:
    return f"{ratio.numerator}:{ratio.denominator}"


def ratio_for_filter(ratio: Fraction) -> str:
    return f"{ratio.numerator}/{ratio.denominator}"


def snap_to_common_ratio(value: float) -> tuple[str, Fraction]:
    """Return the (label, Fraction) of the standard ratio closest to value."""
    best_label, best_ratio = COMMON_RATIOS[0][1], COMMON_RATIOS[0][0]
    best_delta = abs(float(best_ratio) - value)
    for ratio, label in COMMON_RATIOS:
        delta = abs(float(ratio) - value)
        if delta < best_delta:
            best_delta, best_label, best_ratio = delta, label, ratio
    return best_label, best_ratio


def format_time(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:d}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:d}:{secs:02d}"


def safe_label(text: str) -> str:
    """Sanitise a ratio label for use in a filename."""
    return re.sub(r"[^0-9a-zA-Z]+", "_", text).strip("_").lower() or "custom"


def format_size(bytes_: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if bytes_ < 1024:
            return f"{bytes_:.0f} {unit}"
        bytes_ /= 1024
    return f"{bytes_:.1f} TB"


def parse_fps(value: str | None) -> float:
    """Parse an FFprobe frame-rate string like '30000/1001' into a float."""
    if not value or value in ("0/0", "N/A"):
        return 0.0
    try:
        if "/" in value:
            num, den = value.split("/", 1)
            den_f = float(den)
            return float(num) / den_f if den_f else 0.0
        return float(value)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# Video probing
# ---------------------------------------------------------------------------
@dataclass
class VideoInfo:
    path: Path
    width: int
    height: int
    duration: float
    display_aspect: str
    sample_aspect: str
    codec: str
    fps: float = 0.0
    audio_codec: str = "unknown"
    audio_channels: int = 0
    file_size: int = 0
    chapters: list[dict] = field(default_factory=list)

    @property
    def has_audio(self) -> bool:
        return self.audio_codec != "unknown"

    @property
    def pixel_ratio(self) -> float:
        return self.width / self.height if self.height else 1.0

    @property
    def resolution_label(self) -> str:
        return f"{self.width}×{self.height}"

    @property
    def summary(self) -> str:
        audio = f"{self.audio_codec} {self.audio_channels}ch" if self.has_audio else "no audio"
        size = format_size(self.file_size) if self.file_size else ""
        fps_label = f"{self.fps:.3g} fps" if self.fps else ""
        ch_label = f"{len(self.chapters)} chapter{'s' if len(self.chapters) != 1 else ''}" if self.chapters else "no chapters"
        parts = [
            self.resolution_label,
            f"DAR {self.display_aspect}",
            f"SAR {self.sample_aspect}",
            self.codec,
            audio,
            format_time(self.duration),
            ch_label,
        ]
        if fps_label:
            parts.insert(1, fps_label)
        if size:
            parts.append(size)
        return "  •  ".join(parts)


def probe_video(path: Path) -> VideoInfo:
    command = [
        FFPROBE, "-v", "error",
        "-show_entries",
        "stream=width,height,duration,display_aspect_ratio,sample_aspect_ratio,"
        "codec_name,codec_type,channels,avg_frame_rate,r_frame_rate",
        "-show_entries", "format=duration,size",
        "-show_chapters",
        "-of", "json",
        str(path),
    ]
    result = run_hidden(command)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "FFprobe could not read this file.")

    data = json.loads(result.stdout or "{}")
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    raw_chapters = data.get("chapters") or []

    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not video_streams:
        raise RuntimeError("No video stream found.")

    vs = video_streams[0]
    audio_stream = audio_streams[0] if audio_streams else {}
    duration = float(vs.get("duration") or fmt.get("duration") or 0)
    fps = parse_fps(vs.get("avg_frame_rate")) or parse_fps(vs.get("r_frame_rate"))

    # Normalise chapter list: each entry gets index, title, start_sec, end_sec
    chapters: list[dict] = []
    for i, ch in enumerate(raw_chapters):
        tb_num, tb_den = 1, 1
        tb = ch.get("time_base", "1/1")
        if "/" in tb:
            tb_num, tb_den = (int(x) for x in tb.split("/", 1))
        start_sec = float(ch.get("start", 0)) * tb_num / tb_den
        end_sec   = float(ch.get("end",   0)) * tb_num / tb_den
        title = (ch.get("tags") or {}).get("title") or f"Chapter {i + 1}"
        chapters.append({
            "index": i + 1,
            "title": title,
            "start": start_sec,
            "end":   end_sec,
        })

    return VideoInfo(
        path=path,
        width=int(vs.get("width") or 0),
        height=int(vs.get("height") or 0),
        duration=duration,
        display_aspect=vs.get("display_aspect_ratio") or "unknown",
        sample_aspect=vs.get("sample_aspect_ratio") or "unknown",
        codec=vs.get("codec_name") or "unknown",
        fps=fps,
        audio_codec=audio_stream.get("codec_name", "unknown"),
        audio_channels=int(audio_stream.get("channels") or 0),
        file_size=int(fmt.get("size") or 0),
        chapters=chapters,
    )


# ---------------------------------------------------------------------------
# Thumbnail extraction
# ---------------------------------------------------------------------------
def extract_thumbnail(path: Path, size: tuple[int, int] = (240, 135)) -> bytes | None:
    """Return PNG bytes of the first key-frame or None on failure."""
    w, h = size
    command = [
        FFMPEG, "-hide_banner", "-loglevel", "error",
        "-ss", "0",
        "-i", str(path),
        "-vframes", "1",
        "-vf", f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
               f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black",
        "-f", "image2",
        "-vcodec", "png",
        "pipe:1",
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=10,
        )
        return result.stdout if result.returncode == 0 and result.stdout else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Target dimensions + size estimation
# ---------------------------------------------------------------------------
def upscale_dimensions(width: int, height: int, upscale: str, ratio: Fraction | None = None) -> tuple[int, int]:
    if upscale == "none":
        return width, height
    if upscale == "2x":
        return even(width * 2), even(height * 2)

    height_targets = {
        "720p": 720,
        "1080p": 1080,
        "1440p": 1440,
        "2160p": 2160,
    }
    target_height = height_targets.get(upscale)
    if not target_height or height >= target_height:
        return width, height
    target_width = even(target_height * float(ratio)) if ratio else even(width * (target_height / height))
    return target_width, even(target_height)


def target_dims(info: VideoInfo, ratio: Fraction, mode: str, upscale: str = "none") -> tuple[int, int]:
    """Final output canvas dimensions for the given mode (mirrors build_filter)."""
    target = float(ratio)
    source = info.pixel_ratio

    if mode == "stretch":
        if source < target:
            return upscale_dimensions(even(info.height * target), even(info.height), upscale, ratio)
        return upscale_dimensions(even(info.width), even(info.width / target), upscale, ratio)

    if mode == "pad":
        if source > target:
            out_w = even(info.width)
            return upscale_dimensions(out_w, even(out_w / target), upscale, ratio)
        out_h = even(info.height)
        return upscale_dimensions(even(out_h * target), out_h, upscale, ratio)

    if mode == "crop":
        if source > target:
            return upscale_dimensions(even(info.height * target), even(info.height), upscale, ratio)
        return upscale_dimensions(even(info.width), even(info.width / target), upscale, ratio)

    # metadata / chapters_only — pixels unchanged
    return upscale_dimensions(info.width, info.height, upscale, ratio)


def estimate_output_size(
    info: VideoInfo,
    ratio: Fraction,
    mode: str,
    convert_to_mp4: bool,
    crf: int,
    upscale: str = "none",
) -> int | None:
    """Rough output-size estimate in bytes. Heuristic, clearly an approximation."""
    if mode in ("metadata", "chapters_only") and upscale == "none":
        # Container-only changes ≈ source size (minus stripped subs/chapters, negligible).
        return info.file_size or None

    if info.duration <= 0:
        return None

    w, h = target_dims(info, ratio, mode, upscale)
    fps = info.fps or 25.0
    # bits-per-pixel for libx264: ~0.10 at CRF 23, scaling ~x2 every 6 CRF steps.
    bpp = 0.10 * (2 ** ((23 - crf) / 6.0))
    video_bits = w * h * fps * info.duration * bpp
    audio_bits = 192_000 * info.duration if info.has_audio else 0
    return int((video_bits + audio_bits) / 8)


# ---------------------------------------------------------------------------
# Output path
# ---------------------------------------------------------------------------
def default_output_path(
    input_path: Path,
    ratio_label: str,
    mode: str,
    metadata_target: str,
    convert_to_mp4: bool,
    remove_chapters: bool = False,
) -> Path:
    output_suffix = ".mp4" if convert_to_mp4 else input_path.suffix
    mp4_label = "_mp4" if convert_to_mp4 else ""
    if mode == "chapters_only":
        return input_path.with_name(
            f"{input_path.stem}_no_chapters{mp4_label}{output_suffix}"
        )
    suffix = safe_label(ratio_label) or "custom"
    target = metadata_target if mode == "metadata" else "dar"
    chapter_label = "_no_chapters" if remove_chapters else ""
    return input_path.with_name(
        f"{input_path.stem}_aspect_{suffix}_{target}_{mode}{mp4_label}{chapter_label}{output_suffix}"
    )


# ---------------------------------------------------------------------------
# Filter / FFmpeg command builders
# ---------------------------------------------------------------------------
MP4_SAFE_VIDEO_CODECS = {"h264", "hevc", "h265"}


def is_mp4_video_copy_safe(info: VideoInfo) -> bool:
    return info.codec.lower() in MP4_SAFE_VIDEO_CODECS


def encoder_args(codec_key: str, crf: int, preset: str, convert_to_mp4: bool) -> list[str]:
    codec = "libx264" if codec_key == "auto_h264" else codec_key
    if codec == "libx264":
        return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf)]
    if codec == "libx265":
        args = ["-c:v", "libx265", "-preset", preset, "-crf", str(crf)]
        if convert_to_mp4:
            args.extend(["-tag:v", "hvc1"])
        return args
    if codec in {"h264_nvenc", "hevc_nvenc"}:
        args = ["-c:v", codec, "-preset", "p4", "-cq", str(crf), "-b:v", "0"]
        if convert_to_mp4 and codec == "hevc_nvenc":
            args.extend(["-tag:v", "hvc1"])
        return args
    if codec in {"h264_qsv", "hevc_qsv"}:
        args = ["-c:v", codec, "-global_quality", str(crf)]
        if convert_to_mp4 and codec == "hevc_qsv":
            args.extend(["-tag:v", "hvc1"])
        return args
    if codec in {"h264_amf", "hevc_amf"}:
        args = ["-c:v", codec, "-quality", "balanced", "-qp_i", str(crf), "-qp_p", str(crf), "-qp_b", str(crf)]
        if convert_to_mp4 and codec == "hevc_amf":
            args.extend(["-tag:v", "hvc1"])
        return args
    raise ValueError(f"Unknown target video codec: {codec_key}")


def append_upscale_filter(filter_text: str, info: VideoInfo, ratio: Fraction, mode: str, upscale: str) -> str:
    if upscale == "none":
        return filter_text
    width, height = target_dims(info, ratio, mode, upscale)
    base_width, base_height = target_dims(info, ratio, mode, "none")
    if width == base_width and height == base_height:
        return filter_text
    return f"{filter_text},scale={width}:{height}:flags=lanczos"


def build_filter(info: VideoInfo, ratio: Fraction, mode: str, upscale: str = "none") -> str:
    target = float(ratio)
    source = info.pixel_ratio

    if mode == "stretch":
        if source < target:
            w = even(info.height * target)
            h = even(info.height)
        else:
            w = even(info.width)
            h = even(info.width / target)
        return append_upscale_filter(f"scale={w}:{h},setsar=1,setdar={ratio_for_filter(ratio)}", info, ratio, mode, upscale)

    if mode == "pad":
        if source > target:
            out_w = even(info.width)
            out_h = even(out_w / target)
        else:
            out_h = even(info.height)
            out_w = even(out_h * target)
        return append_upscale_filter((
            f"scale={out_w}:{out_h}:force_original_aspect_ratio=decrease,"
            f"pad={out_w}:{out_h}:(ow-iw)/2:(oh-ih)/2:black,"
            f"setsar=1,setdar={ratio_for_filter(ratio)}"
        ), info, ratio, mode, upscale)

    if mode == "crop":
        if source > target:
            crop_w = even(info.height * target)
            crop_h = even(info.height)
        else:
            crop_w = even(info.width)
            crop_h = even(info.width / target)
        return append_upscale_filter(f"crop={crop_w}:{crop_h},setsar=1,setdar={ratio_for_filter(ratio)}", info, ratio, mode, upscale)

    raise ValueError(f"Unknown mode: {mode}")


def build_ffmpeg_command(
    info: VideoInfo,
    output_path: Path,
    ratio: Fraction,
    mode: str,
    metadata_target: str,
    convert_to_mp4: bool,
    crf: int,
    preset: str,
    target_codec: str = "auto_h264",
    upscale: str = "none",
    remove_chapters: bool = False,
) -> list[str]:
    command = [FFMPEG, "-hide_banner", "-y", "-i", str(info.path)]

    if mode == "metadata":
        if metadata_target not in {"dar", "sar"}:
            raise ValueError(f"Unknown metadata target: {metadata_target}")
        should_reencode = upscale != "none" or target_codec != "auto_h264" or (convert_to_mp4 and not is_mp4_video_copy_safe(info))
        command.extend(["-map", "0"])

        if should_reencode:
            filter_name = "setdar" if metadata_target == "dar" else "setsar"
            video_filter = f"{filter_name}={ratio_for_filter(ratio)}"
            if upscale != "none":
                width, height = target_dims(info, ratio, "metadata", upscale)
                if (width, height) != (info.width, info.height):
                    video_filter = f"{video_filter},scale={width}:{height}:flags=lanczos"
            command.extend([
                "-vf", video_filter,
                *encoder_args(target_codec, crf, preset, convert_to_mp4),
            ])
        else:
            command.extend(["-c", "copy"])
            if metadata_target == "dar":
                command.extend(["-aspect", ratio_for_ffmpeg(ratio)])
            elif metadata_target == "sar":
                if info.codec == "h264":
                    command.extend(["-bsf:v",
                        f"h264_metadata=sample_aspect_ratio={ratio_for_filter(ratio)}"])
                elif info.codec in {"hevc", "h265"}:
                    command.extend(["-bsf:v",
                        f"hevc_metadata=sample_aspect_ratio={ratio_for_filter(ratio)}"])
                else:
                    raise ValueError(
                        f"Fast SAR metadata fixes require H.264 or HEVC.\n"
                        f"This file uses '{info.codec}'. Switch to a re-encode mode instead."
                    )
            else:
                raise ValueError(f"Unknown metadata target: {metadata_target}")

        if convert_to_mp4:
            command.extend(["-c:a", "aac", "-b:a", "192k", "-sn", "-movflags", "+faststart"])
    else:
        audio_codec = "aac" if convert_to_mp4 else "copy"
        command.extend([
            "-vf", build_filter(info, ratio, mode, upscale),
            *encoder_args(target_codec, crf, preset, convert_to_mp4),
            "-c:a", audio_codec,
            "-map", "0",
            "-movflags", "+faststart",
        ])
        if convert_to_mp4:
            command.extend(["-b:a", "192k", "-sn"])
        else:
            command.extend(["-c:s", "copy"])

    if remove_chapters:
        command.extend(["-map_chapters", "-1"])
    command.append(str(output_path))
    return command


def build_chapters_only_command(
    info: VideoInfo,
    output_path: Path,
    convert_to_mp4: bool,
    crf: int = 18,
    preset: str = "medium",
    target_codec: str = "auto_h264",
    upscale: str = "none",
) -> list[str]:
    """Strip chapter markers, re-encoding only when MP4 compatibility requires it."""
    command = [FFMPEG, "-hide_banner", "-y", "-i", str(info.path)]
    if convert_to_mp4:
        command.extend(["-map", "0"])
        should_reencode = upscale != "none" or target_codec != "auto_h264" or not is_mp4_video_copy_safe(info)
        if not should_reencode:
            command.extend(["-c:v", "copy"])
        else:
            if upscale != "none":
                width, height = target_dims(info, Fraction(1), "metadata", upscale)
                command.extend(["-vf", f"scale={width}:{height}:flags=lanczos"])
            command.extend(encoder_args(target_codec, crf, preset, convert_to_mp4))
        command.extend(["-c:a", "aac", "-b:a", "192k", "-sn", "-movflags", "+faststart", "-map_chapters", "-1"])
    else:
        if upscale != "none" or target_codec != "auto_h264":
            command.extend(["-map", "0"])
            if upscale != "none":
                width, height = target_dims(info, Fraction(1), "metadata", upscale)
                command.extend(["-vf", f"scale={width}:{height}:flags=lanczos"])
            command.extend([*encoder_args(target_codec, crf, preset, convert_to_mp4), "-c:a", "copy", "-c:s", "copy", "-map_chapters", "-1"])
        else:
            command.extend(["-map", "0", "-c", "copy", "-map_chapters", "-1"])
    command.append(str(output_path))
    return command


def build_aspect_and_strip_chapters_command(
    info: VideoInfo,
    output_path: Path,
    ratio: Fraction,
    mode: str,
    metadata_target: str,
    convert_to_mp4: bool,
    crf: int,
    preset: str,
    target_codec: str = "auto_h264",
    upscale: str = "none",
) -> list[str]:
    """Fix aspect ratio AND strip chapters in one pass."""
    return build_ffmpeg_command(
        info, output_path, ratio, mode, metadata_target, convert_to_mp4, crf, preset,
        target_codec, upscale,
        remove_chapters=True,
    )


# ---------------------------------------------------------------------------
# Tooltip helper
# ---------------------------------------------------------------------------
class Tooltip:
    """Simple black-background tooltip."""

    def __init__(self, widget: tk.Widget, text: str) -> None:
        self.widget = widget
        self.text = text
        self._tip: tk.Toplevel | None = None
        widget.bind("<Enter>", self._show)
        widget.bind("<Leave>", self._hide)

    def _show(self, _event: object = None) -> None:
        if self._tip:
            return
        x = self.widget.winfo_rootx() + 20
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self._tip = tk.Toplevel(self.widget)
        self._tip.wm_overrideredirect(True)
        self._tip.wm_geometry(f"+{x}+{y}")
        lbl = tk.Label(
            self._tip, text=self.text, justify=tk.LEFT,
            background="#18191c", foreground="#c1c2c5",
            font=("Segoe UI", 9), wraplength=340,
            padx=8, pady=6, relief=tk.FLAT, borderwidth=1,
        )
        lbl.pack()

    def _hide(self, _event: object = None) -> None:
        if self._tip:
            self._tip.destroy()
            self._tip = None


# ---------------------------------------------------------------------------
# Batch queue item
# ---------------------------------------------------------------------------
@dataclass
class BatchItem:
    path: Path
    info: VideoInfo | None = None
    status: str = "queued"   # queued | probing | ready | processing | done | error | skipped
    message: str = ""
    output_path: Path | None = None


# ---------------------------------------------------------------------------
# Main application
# ---------------------------------------------------------------------------
class AspectForgeApp(tk.Tk if not _DND_AVAILABLE else TkinterDnD.Tk):  # type: ignore[misc]

    def __init__(self) -> None:
        super().__init__()
        self.title(APP_TITLE)
        self.prefs = load_prefs()
        self.geometry(self.prefs.get("geometry", "960x780"))
        self.minsize(860, 660)
        self.configure(bg=C["bg"])

        self.batch: list[BatchItem] = []
        self.worker: threading.Thread | None = None
        self.process: subprocess.Popen | None = None  # type: ignore[type-arg]
        self.events: queue.Queue[tuple[str, object]] = queue.Queue()
        self._start_time: float = 0.0
        self._thumb_image: tk.PhotoImage | None = None
        self._last_output_dir: Path | None = None
        self._aspect_widgets: list[tk.Widget] = []
        self._chapter_source_path: Path | None = None  # file whose chapters are shown
        self._current_chapters: list[dict] = []         # chapters currently listed
        self._tree_sort: tuple[str, bool] | None = None
        self._chapter_sort: tuple[str, bool] | None = None

        # Tk variables (seeded from saved prefs where sensible)
        p = self.prefs
        self.output_dir_var      = tk.StringVar(value=p.get("output_dir", ""))
        self.preset_var          = tk.StringVar(value=p.get("preset", "16:9 widescreen"))
        self.custom_ratio_var    = tk.StringVar(value=p.get("custom_ratio", "16:9"))
        self.mode_var            = tk.StringVar(value=p.get("mode", "metadata"))
        self.metadata_target_var = tk.StringVar(value=p.get("metadata_target", "dar"))
        self.convert_to_mp4_var  = tk.BooleanVar(value=p.get("convert_to_mp4", False))
        self.crf_var             = tk.StringVar(value=str(p.get("crf", "18")))
        self.preset_speed_var    = tk.StringVar(value=p.get("speed", "medium"))
        self.target_codec_var    = tk.StringVar(value=choice_label(p.get("target_codec", "auto_h264"), VIDEO_CODEC_LABELS, "auto_h264"))
        self.upscale_var         = tk.StringVar(value=choice_label(p.get("upscale", "none"), UPSCALE_LABELS, "none"))
        self.info_var            = tk.StringVar(value="Add video files to begin.")
        self.estimate_var        = tk.StringVar(value="")
        self.status_var          = tk.StringVar(value="Ready")
        self.elapsed_var         = tk.StringVar(value="")
        self.progress_var        = tk.DoubleVar(value=0)
        self.overall_var         = tk.DoubleVar(value=0)
        self.remove_chapters_var = tk.BooleanVar(value=p.get("remove_chapters", False))
        self.chapters_only_var   = tk.BooleanVar(value=p.get("chapters_only", False))

        self._apply_theme()
        self._build_ui()
        self._bind_shortcuts()

        # Live estimate refresh on relevant changes
        for var in (self.crf_var, self.custom_ratio_var, self.target_codec_var, self.upscale_var):
            var.trace_add("write", lambda *_: self._refresh_estimate())
        self.convert_to_mp4_var.trace_add("write", lambda *_: self._refresh_estimate())

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._drain_events)
        self.after(500, self._tick_elapsed)
        self._on_chapter_options_changed()

    # ------------------------------------------------------------------
    # Theme
    # ------------------------------------------------------------------
    def _apply_theme(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")

        style.configure(".",
            background=C["bg"], foreground=C["fg"],
            font=("Segoe UI", 10), troughcolor=C["surface2"],
            bordercolor=C["border"], darkcolor=C["surface"], lightcolor=C["surface"],
            selectbackground=C["accent"], selectforeground="#ffffff",
        )
        style.configure("TFrame",       background=C["bg"])
        style.configure("Surface.TFrame", background=C["surface"])
        style.configure("TLabel",       background=C["bg"],      foreground=C["fg"])
        style.configure("Dim.TLabel",   background=C["bg"],      foreground=C["fg_dim"],  font=("Segoe UI", 9))
        style.configure("Surface.TLabel", background=C["surface"], foreground=C["fg"])
        style.configure("Title.TLabel", background=C["bg"],      foreground=C["fg_bright"], font=("Segoe UI", 16, "bold"))
        style.configure("Sub.TLabel",   background=C["bg"],      foreground=C["fg_dim"],  font=("Segoe UI", 9))

        style.configure("TLabelframe",       background=C["bg"],     bordercolor=C["border"])
        style.configure("TLabelframe.Label", background=C["bg"],     foreground=C["accent"],  font=("Segoe UI", 9, "bold"))

        style.configure("TEntry",
            fieldbackground=C["surface2"], foreground=C["fg_bright"],
            bordercolor=C["border"], insertcolor=C["fg"],
        )
        style.map("TEntry", bordercolor=[("focus", C["accent"])])

        style.configure("TCombobox",
            fieldbackground=C["surface2"], foreground=C["fg_bright"],
            background=C["surface2"], arrowcolor=C["fg"],
            bordercolor=C["border"],
        )
        self.option_add("*TCombobox*Listbox.background", C["surface2"])
        self.option_add("*TCombobox*Listbox.foreground", C["fg"])
        self.option_add("*TCombobox*Listbox.selectBackground", C["accent"])

        style.configure("TSpinbox",
            fieldbackground=C["surface2"], foreground=C["fg_bright"],
            background=C["surface"], arrowcolor=C["fg"],
            bordercolor=C["border"],
        )

        style.configure("TButton",
            background=C["surface2"], foreground=C["fg_bright"],
            bordercolor=C["border"], padding=(10, 5),
        )
        style.map("TButton",
            background=[("active", C["surface"]), ("pressed", C["border"])],
            foreground=[("disabled", C["fg_dim"])],
        )
        style.configure("Accent.TButton",
            background=C["accent"], foreground="#ffffff",
            bordercolor=C["accent_dk"], font=("Segoe UI", 10, "bold"), padding=(14, 6),
        )
        style.map("Accent.TButton",
            background=[("active", C["accent_dk"]), ("disabled", C["border"])],
        )

        style.configure("TRadiobutton",
            background=C["bg"], foreground=C["fg"],
            indicatorcolor=C["surface2"], indicatorbackground=C["surface2"],
        )
        style.map("TRadiobutton",
            background=[("active", C["bg"])],
            indicatorcolor=[("selected", C["accent"])],
            foreground=[("disabled", C["fg_dim"])],
        )

        style.configure("TCheckbutton",
            background=C["bg"], foreground=C["fg"],
        )
        style.map("TCheckbutton",
            background=[("active", C["bg"])],
            indicatorcolor=[("selected", C["accent"]), ("!selected", C["surface2"])],
            foreground=[("disabled", C["fg_dim"])],
        )

        style.configure("TProgressbar",
            troughcolor=C["surface2"], background=C["accent"],
            bordercolor=C["surface2"], darkcolor=C["accent"], lightcolor=C["accent"],
        )
        style.configure("Overall.Horizontal.TProgressbar",
            troughcolor=C["surface2"], background=C["success"],
            bordercolor=C["surface2"], darkcolor=C["success"], lightcolor=C["success"],
        )

        style.configure("Treeview",
            background=C["surface"], foreground=C["fg"],
            fieldbackground=C["surface"], bordercolor=C["border"],
            rowheight=26,
        )
        style.configure("Treeview.Heading",
            background=C["surface2"], foreground=C["fg_dim"],
            bordercolor=C["border"], font=("Segoe UI", 9, "bold"),
        )
        style.map("Treeview",
            background=[("selected", C["accent_dk"])],
            foreground=[("selected", "#ffffff")],
        )

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self) -> None:
        self._build_menubar()

        root = ttk.Frame(self, padding=16)
        root.pack(fill=tk.BOTH, expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        self._build_header(root)
        self._build_options(root)
        self._build_main_area(root)
        self._build_statusbar(root)

    def _build_menubar(self) -> None:
        menubar = tk.Menu(self)

        # --- File ---
        filem = tk.Menu(menubar, tearoff=0)
        filem.add_command(label="Add Files…", accelerator="Ctrl+O", command=self._choose_files)
        filem.add_command(label="Add Folder…", command=self._choose_input_folder)
        filem.add_command(label="Choose Output Folder…", command=self._choose_output_dir)
        filem.add_command(label="Open Output Folder", command=self._open_output_folder)
        filem.add_separator()
        filem.add_command(label="Rescan All Files", command=self._rescan_all)
        filem.add_command(label="Rescan Selected", command=self._rescan_selected)
        filem.add_separator()
        filem.add_command(label="Remove Selected", command=self._remove_selected)
        filem.add_command(label="Clear Queue", command=self._clear_files)
        filem.add_separator()
        filem.add_command(label="Exit", command=self._on_close)
        menubar.add_cascade(label="File", menu=filem)

        # --- Tools / actions ---
        toolsm = tk.Menu(menubar, tearoff=0)
        toolsm.add_command(label="Run / Fix", accelerator="Ctrl+R", command=self._start_fix)
        toolsm.add_command(label="Cancel", accelerator="Esc", command=self._cancel_fix)
        toolsm.add_separator()
        toolsm.add_command(label="Rescan All Files", command=self._rescan_all)
        toolsm.add_command(label="Rescan Selected", command=self._rescan_selected)
        toolsm.add_separator()
        toolsm.add_command(label="Detect Ratio from Selected", command=self._detect_ratio)
        toolsm.add_command(label="Play Selected Chapter", command=self._play_selected_chapter)
        toolsm.add_separator()
        toolsm.add_command(label="Move Selected Up", command=lambda: self._move_selected(-1))
        toolsm.add_command(label="Move Selected Down", command=lambda: self._move_selected(1))
        toolsm.add_separator()
        toolsm.add_command(label="Clear Log", accelerator="Ctrl+L", command=self._clear_log)
        menubar.add_cascade(label="Tools", menu=toolsm)

        # --- Options (detailed toggles) ---
        optm = tk.Menu(menubar, tearoff=0)
        mode_menu = tk.Menu(optm, tearoff=0)
        for value, label in MODE_LABELS.items():
            mode_menu.add_radiobutton(label=label, value=value,
                                      variable=self.mode_var, command=self._on_mode_changed)
        optm.add_cascade(label="Mode", menu=mode_menu)
        meta_menu = tk.Menu(optm, tearoff=0)
        for value, label in METADATA_TARGET_LABELS.items():
            meta_menu.add_radiobutton(label=label, value=value,
                                      variable=self.metadata_target_var)
        optm.add_cascade(label="Metadata target", menu=meta_menu)
        optm.add_separator()
        optm.add_checkbutton(label="Convert output to MP4", variable=self.convert_to_mp4_var)
        codec_menu = tk.Menu(optm, tearoff=0)
        for _key, label in VIDEO_CODEC_LABELS.items():
            codec_menu.add_radiobutton(label=label, value=label,
                                       variable=self.target_codec_var)
        optm.add_cascade(label="Target video codec", menu=codec_menu)
        upscale_menu = tk.Menu(optm, tearoff=0)
        for _key, label in UPSCALE_LABELS.items():
            upscale_menu.add_radiobutton(label=label, value=label,
                                         variable=self.upscale_var)
        optm.add_cascade(label="Upscale", menu=upscale_menu)
        optm.add_checkbutton(label="Strip chapters from output",
                             variable=self.remove_chapters_var,
                             command=self._on_chapter_options_changed)
        optm.add_checkbutton(label="Strip chapters only (no aspect change)",
                             variable=self.chapters_only_var,
                             command=self._on_chapter_options_changed)
        menubar.add_cascade(label="Options", menu=optm)

        # --- Help ---
        helpm = tk.Menu(menubar, tearoff=0)
        helpm.add_command(label="User Guide", command=self._show_help)
        helpm.add_command(label="Keyboard Shortcuts", command=self._show_shortcuts)
        helpm.add_separator()
        helpm.add_command(label="Save Help File…", command=self._save_help_file)
        helpm.add_separator()
        helpm.add_command(label="About", command=self._show_about)
        menubar.add_cascade(label="Help", menu=helpm)

        self.config(menu=menubar)

    def _build_header(self, parent: ttk.Frame) -> None:
        hdr = ttk.Frame(parent)
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 14))
        hdr.columnconfigure(1, weight=1)

        bar = tk.Frame(hdr, width=4, background=C["accent"])
        bar.grid(row=0, column=0, rowspan=2, sticky="ns", padx=(0, 12))

        ttk.Label(hdr, text=APP_TITLE, style="Title.TLabel").grid(row=0, column=1, sticky="w")
        ttk.Label(hdr, text="Correct DAR / SAR metadata or rebuild the video frame with FFmpeg.",
                  style="Sub.TLabel").grid(row=1, column=1, sticky="w")

        ttk.Label(hdr,
            text="Ctrl+O  add files   •   Ctrl+R  run   •   Esc  cancel   •   Ctrl+L  clear log",
            style="Dim.TLabel",
        ).grid(row=0, column=2, rowspan=2, sticky="e")

    def _build_options(self, parent: ttk.Frame) -> None:
        opts = ttk.LabelFrame(parent, text="FIX OPTIONS", padding=14)
        opts.grid(row=1, column=0, sticky="ew", pady=(0, 12))
        for col in range(6):
            opts.columnconfigure(col, weight=1)

        for col, label in enumerate(["Target ratio", "Custom ratio", "Mode", "", "CRF", "Speed"]):
            ttk.Label(opts, text=label, foreground=C["fg_dim"],
                      font=("Segoe UI", 8, "bold")).grid(row=0, column=col, sticky="w", padx=(0, 10))

        preset_cb = ttk.Combobox(opts, textvariable=self.preset_var,
                                 values=list(ASPECT_PRESETS), state="readonly", width=16)
        preset_cb.grid(row=1, column=0, sticky="ew", padx=(0, 10), pady=(3, 0))
        preset_cb.bind("<<ComboboxSelected>>", self._on_ratio_preset)
        self._aspect_widgets.append(preset_cb)

        # Custom ratio entry + Detect button share the cell
        ratio_cell = ttk.Frame(opts)
        ratio_cell.grid(row=1, column=1, sticky="ew", padx=(0, 10), pady=(3, 0))
        ratio_cell.columnconfigure(0, weight=1)
        ratio_entry = ttk.Entry(ratio_cell, textvariable=self.custom_ratio_var, width=8)
        ratio_entry.grid(row=0, column=0, sticky="ew")
        Tooltip(ratio_entry, "Enter any ratio: 16:9, 4:3, 1.333, 2.35/1, etc.")
        detect_btn = ttk.Button(ratio_cell, text="Detect", width=7, command=self._detect_ratio)
        detect_btn.grid(row=0, column=1, padx=(4, 0))
        Tooltip(detect_btn, "Read the selected file's actual pixel ratio and snap to "
                            "the nearest standard ratio.")
        self._aspect_widgets.extend([ratio_entry, detect_btn])

        mode_frame = ttk.Frame(opts)
        mode_frame.grid(row=1, column=2, columnspan=2, sticky="ew", padx=(0, 10))
        for i, (value, label) in enumerate(MODE_LABELS.items()):
            rb = ttk.Radiobutton(mode_frame, text=label, variable=self.mode_var,
                                 value=value, command=self._on_mode_changed)
            rb.grid(row=i // 2, column=i % 2, sticky="w", padx=(0, 14), pady=2)
            Tooltip(rb, MODE_TIPS[value])
            self._aspect_widgets.append(rb)

        crf_spin = ttk.Spinbox(opts, from_=14, to=30, textvariable=self.crf_var, width=5)
        crf_spin.grid(row=1, column=4, sticky="w", pady=(3, 0))
        Tooltip(crf_spin, "CRF: quality for re-encode modes. Lower = better quality, bigger file. "
                          "18 is near-lossless; 23 is default; 28 is acceptable for web.")
        self._aspect_widgets.append(crf_spin)

        speed_cb = ttk.Combobox(opts, textvariable=self.preset_speed_var,
                                values=["ultrafast","superfast","veryfast","faster","fast","medium","slow"],
                                state="readonly", width=10)
        speed_cb.grid(row=1, column=5, sticky="ew", pady=(3, 0))
        Tooltip(speed_cb, "Encoder speed preset. Slower = smaller file at same quality. "
                          "'medium' is a good balance.")
        self._aspect_widgets.append(speed_cb)

        extra = ttk.Frame(opts)
        extra.grid(row=2, column=0, columnspan=6, sticky="ew", pady=(12, 0))

        ttk.Label(extra, text="Metadata target:", foreground=C["fg_dim"],
                  font=("Segoe UI", 9)).pack(side=tk.LEFT, padx=(0, 10))

        self._meta_buttons: list[ttk.Radiobutton] = []
        for value, label in METADATA_TARGET_LABELS.items():
            rb = ttk.Radiobutton(extra, text=label, variable=self.metadata_target_var, value=value)
            rb.pack(side=tk.LEFT, padx=(0, 16))
            self._meta_buttons.append(rb)
        Tooltip(extra.winfo_children()[-1],
                "SAR fix only supported for H.264 and HEVC. Use DAR for everything else.")

        sep = ttk.Frame(extra, width=1, style="Surface.TFrame")
        sep.pack(side=tk.LEFT, fill=tk.Y, padx=12)

        mp4_cb = ttk.Checkbutton(extra, text="Convert output to MP4",
                                 variable=self.convert_to_mp4_var)
        mp4_cb.pack(side=tk.LEFT)
        Tooltip(mp4_cb, "Re-mux (or re-encode if needed) the output into an MP4 container. "
                        "Useful for maximum compatibility.")

        encode_row = ttk.Frame(opts)
        encode_row.grid(row=3, column=0, columnspan=6, sticky="ew", pady=(10, 0))
        encode_row.columnconfigure(1, weight=1)
        encode_row.columnconfigure(3, weight=1)

        ttk.Label(encode_row, text="Target video codec:", foreground=C["fg_dim"],
                  font=("Segoe UI", 9)).grid(row=0, column=0, sticky="w", padx=(0, 10))
        codec_cb = ttk.Combobox(
            encode_row,
            textvariable=self.target_codec_var,
            values=list(VIDEO_CODEC_LABELS.values()),
            state="readonly",
            width=18,
        )
        codec_cb.grid(row=0, column=1, sticky="ew", padx=(0, 18))
        codec_cb.set(choice_label(self.target_codec_var.get(), VIDEO_CODEC_LABELS, "auto_h264"))
        Tooltip(codec_cb, "Used whenever the job re-encodes video. GPU encoders require matching hardware and FFmpeg support.")
        self._aspect_widgets.append(codec_cb)

        ttk.Label(encode_row, text="Upscale:", foreground=C["fg_dim"],
                  font=("Segoe UI", 9)).grid(row=0, column=2, sticky="w", padx=(0, 10))
        upscale_cb = ttk.Combobox(
            encode_row,
            textvariable=self.upscale_var,
            values=list(UPSCALE_LABELS.values()),
            state="readonly",
            width=16,
        )
        upscale_cb.grid(row=0, column=3, sticky="ew")
        upscale_cb.set(choice_label(self.upscale_var.get(), UPSCALE_LABELS, "none"))
        Tooltip(upscale_cb, "Upscales only when the corrected output is smaller than the selected target, except 2x.")
        self._aspect_widgets.append(upscale_cb)

        ch_row = ttk.Frame(opts)
        ch_row.grid(row=4, column=0, columnspan=6, sticky='ew', pady=(10, 0))

        tk.Frame(ch_row, height=1, bg=C['border']).pack(fill=tk.X, pady=(0, 8))

        ttk.Label(ch_row, text='CHAPTERS', foreground=C['fg_dim'],
                  font=('Segoe UI', 8, 'bold')).pack(side=tk.LEFT, padx=(0, 14))

        ch_strip = ttk.Checkbutton(
            ch_row, text='Strip chapters from output',
            variable=self.remove_chapters_var,
            command=self._on_chapter_options_changed,
        )
        ch_strip.pack(side=tk.LEFT, padx=(0, 20))
        Tooltip(ch_strip,
            'Removes all chapter markers from the output file. '
            'Fast metadata-only operation when combined with metadata mode.')

        ch_only = ttk.Checkbutton(
            ch_row, text='Strip chapters only (no aspect change)',
            variable=self.chapters_only_var,
            command=self._on_chapter_options_changed,
        )
        ch_only.pack(side=tk.LEFT)
        Tooltip(ch_only,
            'Copies the file stream-for-stream and removes chapter markers only. '
            'Aspect ratio settings above are ignored. Very fast, no quality loss.')

        self._on_mode_changed()

    def _build_main_area(self, parent: ttk.Frame) -> None:
        pane = ttk.Frame(parent)
        pane.grid(row=2, column=0, sticky="nsew")
        pane.columnconfigure(0, weight=1)
        pane.columnconfigure(1, weight=0)
        pane.rowconfigure(0, weight=1)

        left = ttk.Frame(pane)
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 10))
        left.rowconfigure(1, weight=1)
        left.rowconfigure(3, weight=1)
        left.columnconfigure(0, weight=1)

        self._build_file_panel(left)
        self._build_log_panel(left)

        right = ttk.Frame(pane, width=250)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(3, weight=1)

        self._build_thumb_panel(right)
        self._build_info_panel(right)
        self._build_action_panel(right)

    def _build_file_panel(self, parent: ttk.Frame) -> None:
        hdr = ttk.Frame(parent)
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        hdr.columnconfigure(0, weight=1)

        ttk.Label(hdr, text="FILES", foreground=C["fg_dim"],
                  font=("Segoe UI", 8, "bold")).grid(row=0, column=0, sticky="w")

        btn_frame = ttk.Frame(hdr)
        btn_frame.grid(row=0, column=1)
        ttk.Button(btn_frame, text="+ Add",      command=self._choose_files).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btn_frame, text="+ Folder",   command=self._choose_input_folder).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btn_frame, text="↑",          width=3, command=lambda: self._move_selected(-1)).pack(side=tk.LEFT, padx=(0, 2))
        ttk.Button(btn_frame, text="↓",          width=3, command=lambda: self._move_selected(1)).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btn_frame, text="Rescan",     command=self._rescan_selected_or_all).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btn_frame, text="Remove",     command=self._remove_selected).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(btn_frame, text="Clear",      command=self._clear_files).pack(side=tk.LEFT)

        tree_frame = ttk.Frame(parent)
        tree_frame.grid(row=1, column=0, sticky="nsew", pady=(0, 8))
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)

        self.tree = ttk.Treeview(
            tree_frame,
            columns=("file", "resolution", "codec", "duration", "chapters", "status"),
            show="headings",
            selectmode="extended",
            height=6,
        )
        for col, heading, width, anchor in [
            ("file",       FILE_TREE_HEADINGS["file"],       240, "w"),
            ("resolution", FILE_TREE_HEADINGS["resolution"],  90, "w"),
            ("codec",      FILE_TREE_HEADINGS["codec"],       70, "w"),
            ("duration",   FILE_TREE_HEADINGS["duration"],    75, "w"),
            ("chapters",   FILE_TREE_HEADINGS["chapters"],    70, "center"),
            ("status",     FILE_TREE_HEADINGS["status"],      90, "w"),
        ]:
            self.tree.heading(col, text=heading, command=lambda c=col: self._sort_file_tree(c))
            self.tree.column(col, width=width, minwidth=50, anchor=anchor)

        # Row tag styling (zebra + status tint)
        self.tree.tag_configure("evenrow", background=C["row_even"])
        self.tree.tag_configure("oddrow",  background=C["row_odd"])
        self.tree.tag_configure("donerow",  background=C["row_done"],  foreground=C["success"])
        self.tree.tag_configure("errorrow", background=C["row_error"], foreground=C["error"])

        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)
        self.tree.bind("<Double-1>", self._on_tree_double)
        self.tree.bind("<Button-3>", self._on_tree_right_click)

        if _DND_AVAILABLE:
            self.tree.drop_target_register(DND_FILES)
            self.tree.dnd_bind("<<Drop>>", self._on_dnd_drop)
            ttk.Label(parent,
                text="✦  Drag & drop video files here  •  double-click a finished file to open it  ✦",
                foreground=C["fg_dim"], font=("Segoe UI", 8),
            ).grid(row=2, column=0, pady=(0, 4))
        else:
            ttk.Label(parent,
                text="Tip: install tkinterdnd2 to enable drag-and-drop  •  double-click a finished file to open it",
                foreground=C["fg_dim"], font=("Segoe UI", 8),
            ).grid(row=2, column=0, pady=(0, 4))

    def _build_log_panel(self, parent: ttk.Frame) -> None:
        ttk.Label(parent, text="LOG", foreground=C["fg_dim"],
                  font=("Segoe UI", 8, "bold")).grid(row=3, column=0, sticky="w", pady=(4, 4))

        log_frame = ttk.Frame(parent)
        log_frame.grid(row=4, column=0, sticky="nsew")
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)

        self.log = tk.Text(
            log_frame, height=8, wrap=tk.WORD,
            font=("Consolas", 9),
            bg=C["surface"], fg=C["fg"],
            insertbackground=C["fg"],
            selectbackground=C["accent_dk"],
            relief=tk.FLAT, borderwidth=0,
            padx=8, pady=6,
        )
        log_sb = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log.yview)
        self.log.configure(yscrollcommand=log_sb.set)
        self.log.grid(row=0, column=0, sticky="nsew")
        log_sb.grid(row=0, column=1, sticky="ns")

        self.log.tag_configure("error",   foreground=C["error"])
        self.log.tag_configure("success", foreground=C["success"])
        self.log.tag_configure("warn",    foreground=C["warning"])
        self.log.tag_configure("dim",     foreground=C["fg_dim"])
        self.log.tag_configure("cmd",     foreground="#74c0fc", font=("Consolas", 8))

    def _build_thumb_panel(self, parent: ttk.Frame) -> None:
        thumb_outer = tk.Frame(parent, bg=C["thumb_bg"],
                               width=244, height=140,
                               highlightbackground=C["border"], highlightthickness=1)
        thumb_outer.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        thumb_outer.grid_propagate(False)
        thumb_outer.columnconfigure(0, weight=1)
        thumb_outer.rowconfigure(0, weight=1)

        self.thumb_label = tk.Label(
            thumb_outer, bg=C["thumb_bg"], fg=C["fg_dim"],
            text="No preview", font=("Segoe UI", 9),
        )
        self.thumb_label.grid(row=0, column=0)

    def _build_info_panel(self, parent: ttk.Frame) -> None:
        info_frame = ttk.LabelFrame(parent, text="VIDEO INFO", padding=10)
        info_frame.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        info_frame.columnconfigure(0, weight=1)

        self.info_label = tk.Label(
            info_frame, textvariable=self.info_var,
            bg=C["bg"], fg=C["fg"], font=("Segoe UI", 8),
            wraplength=230, justify=tk.LEFT, anchor="w",
        )
        self.info_label.grid(row=0, column=0, sticky="ew")

        self.estimate_label = tk.Label(
            info_frame, textvariable=self.estimate_var,
            bg=C["bg"], fg=C["accent"], font=("Segoe UI", 8, "bold"),
            wraplength=230, justify=tk.LEFT, anchor="w",
        )
        self.estimate_label.grid(row=1, column=0, sticky="ew", pady=(6, 0))

        ch_frame = ttk.LabelFrame(parent, text="CHAPTERS", padding=8)
        ch_frame.grid(row=2, column=0, sticky="ew", pady=(0, 10))
        ch_frame.columnconfigure(0, weight=1)

        ch_tree_frame = ttk.Frame(ch_frame)
        ch_tree_frame.grid(row=0, column=0, sticky="nsew")
        ch_tree_frame.columnconfigure(0, weight=1)

        self.ch_tree = ttk.Treeview(
            ch_tree_frame,
            columns=("idx", "title", "start", "end", "duration"),
            show="headings",
            height=4,
            selectmode="browse",
        )
        for col, heading, width in [
            ("idx",      CHAPTER_TREE_HEADINGS["idx"],        28),
            ("title",    CHAPTER_TREE_HEADINGS["title"],     110),
            ("start",    CHAPTER_TREE_HEADINGS["start"],      52),
            ("end",      CHAPTER_TREE_HEADINGS["end"],        52),
            ("duration", CHAPTER_TREE_HEADINGS["duration"],   48),
        ]:
            self.ch_tree.heading(col, text=heading, command=lambda c=col: self._sort_chapter_tree(c))
            self.ch_tree.column(col, width=width, minwidth=24, anchor="w")

        ch_sb = ttk.Scrollbar(ch_tree_frame, orient=tk.VERTICAL, command=self.ch_tree.yview)
        self.ch_tree.configure(yscrollcommand=ch_sb.set)
        self.ch_tree.grid(row=0, column=0, sticky="ew")
        ch_sb.grid(row=0, column=1, sticky="ns")
        self.ch_tree.bind("<Double-1>", lambda _e: self._play_selected_chapter())
        self.ch_tree.bind("<Button-3>", self._on_chapter_right_click)
        self.ch_tree.bind("<<TreeviewSelect>>", self._on_chapter_select)

        self.play_ch_btn = ttk.Button(
            ch_frame, text="▶  Play selected chapter",
            command=self._play_selected_chapter, state=tk.DISABLED,
        )
        self.play_ch_btn.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        Tooltip(self.play_ch_btn,
                "Play the highlighted chapter from its start using ffplay. "
                "If ffplay isn't installed, the file opens in your default player.")

        self.ch_none_label = ttk.Label(
            ch_frame, text="No chapters found.",
            foreground=C["fg_dim"], font=("Segoe UI", 8),
        )

        out_frame = ttk.LabelFrame(parent, text="OUTPUT FOLDER", padding=10)
        out_frame.grid(row=3, column=0, sticky="ew", pady=(0, 10))
        out_frame.columnconfigure(0, weight=1)

        ttk.Entry(out_frame, textvariable=self.output_dir_var, width=22).grid(
            row=0, column=0, sticky="ew", pady=(0, 6))
        ttk.Button(out_frame, text="Browse...", command=self._choose_output_dir).grid(
            row=1, column=0, sticky="ew")
        ttk.Label(out_frame,
            text="Leave blank to save beside source file.",
            foreground=C["fg_dim"], font=("Segoe UI", 8),
            background=C["bg"],
        ).grid(row=2, column=0, sticky="w", pady=(4, 0))

    def _build_action_panel(self, parent: ttk.Frame) -> None:
        act = ttk.Frame(parent)
        act.grid(row=4, column=0, sticky="sew")
        act.columnconfigure(0, weight=1)

        ttk.Label(act, text="Current file", foreground=C["fg_dim"],
                  font=("Segoe UI", 8)).grid(row=0, column=0, sticky="w")
        self.progress = ttk.Progressbar(act, variable=self.progress_var,
                                        maximum=100, style="TProgressbar")
        self.progress.grid(row=1, column=0, sticky="ew", pady=(2, 6))

        ttk.Label(act, text="Overall batch", foreground=C["fg_dim"],
                  font=("Segoe UI", 8)).grid(row=2, column=0, sticky="w")
        self.overall = ttk.Progressbar(act, variable=self.overall_var,
                                       maximum=100, style="Overall.Horizontal.TProgressbar")
        self.overall.grid(row=3, column=0, sticky="ew", pady=(2, 10))

        self.start_btn = ttk.Button(
            act, text="▶  Run",
            style="Accent.TButton", command=self._start_fix,
        )
        self.start_btn.grid(row=4, column=0, sticky="ew", pady=(0, 6))

        self.cancel_btn = ttk.Button(
            act, text="✕  Cancel", command=self._cancel_fix, state=tk.DISABLED,
        )
        self.cancel_btn.grid(row=5, column=0, sticky="ew", pady=(0, 6))

        self.open_out_btn = ttk.Button(
            act, text="📂  Open Output Folder", command=self._open_output_folder,
            state=tk.DISABLED,
        )
        self.open_out_btn.grid(row=6, column=0, sticky="ew")

    def _build_statusbar(self, parent: ttk.Frame) -> None:
        bar = tk.Frame(parent, bg=C["surface2"], height=28)
        bar.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        bar.columnconfigure(1, weight=1)

        tk.Frame(bar, width=4, bg=C["accent"]).grid(row=0, column=0, sticky="ns")

        tk.Label(bar, textvariable=self.status_var,
                 bg=C["surface2"], fg=C["fg"],
                 font=("Segoe UI", 9), anchor="w", padx=10,
                 ).grid(row=0, column=1, sticky="ew")

        tk.Label(bar, textvariable=self.elapsed_var,
                 bg=C["surface2"], fg=C["fg_dim"],
                 font=("Segoe UI", 9), anchor="e", padx=10,
                 ).grid(row=0, column=2, sticky="e")

    # ------------------------------------------------------------------
    # Keyboard shortcuts
    # ------------------------------------------------------------------
    def _bind_shortcuts(self) -> None:
        self.bind("<Control-o>", lambda _: self._choose_files())
        self.bind("<Control-r>", lambda _: self._start_fix())
        self.bind("<Escape>",    lambda _: self._cancel_fix())
        self.bind("<Control-l>", lambda _: self._clear_log())

    # ------------------------------------------------------------------
    # File management
    # ------------------------------------------------------------------
    def _choose_files(self) -> None:
        result = self._show_add_files_dialog(Path(self.prefs.get("last_dir", str(Path.home()))))
        if not result:
            return
        folder, paths = result
        self.prefs["last_dir"] = str(folder)
        save_prefs(self.prefs)
        self._add_files(paths)

    def _show_add_files_dialog(self, initial: Path) -> tuple[Path, list[Path]] | None:
        folder = initial if initial.exists() and initial.is_dir() else Path.home()
        result: dict[str, tuple[Path, list[Path]] | None] = {"value": None}
        current_files: list[Path] = []

        win = tk.Toplevel(self)
        win.title("Add Video Files")
        win.configure(bg=C["bg"])
        win.geometry("720x520")
        win.minsize(580, 420)
        win.transient(self)
        win.grab_set()

        root = ttk.Frame(win, padding=12)
        root.pack(fill=tk.BOTH, expand=True)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)

        folder_var = tk.StringVar(value=str(folder))
        status_var = tk.StringVar()

        top = ttk.Frame(root)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="Folder").grid(row=0, column=0, sticky="w", padx=(0, 8))
        folder_entry = ttk.Entry(top, textvariable=folder_var)
        folder_entry.grid(row=0, column=1, sticky="ew", padx=(0, 8))

        list_frame = ttk.Frame(root)
        list_frame.grid(row=2, column=0, sticky="nsew", pady=(10, 8))
        list_frame.rowconfigure(0, weight=1)
        list_frame.columnconfigure(0, weight=1)

        files_box = tk.Listbox(
            list_frame,
            selectmode=tk.EXTENDED,
            bg=C["surface"],
            fg=C["fg"],
            selectbackground=C["accent_dk"],
            selectforeground="#ffffff",
            relief=tk.FLAT,
            activestyle="none",
            font=("Segoe UI", 10),
        )
        files_scroll = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=files_box.yview)
        files_box.configure(yscrollcommand=files_scroll.set)
        files_box.grid(row=0, column=0, sticky="nsew")
        files_scroll.grid(row=0, column=1, sticky="ns")

        def refresh(target: Path | None = None) -> None:
            nonlocal folder, current_files
            folder = target if target is not None else Path(folder_var.get()).expanduser()
            folder_var.set(str(folder))
            current_files = self._video_files_in_folder(folder)
            files_box.delete(0, tk.END)
            for path in current_files:
                files_box.insert(tk.END, path.name)
            count = len(current_files)
            suffix = "s" if count != 1 else ""
            status_var.set(f"{count} supported video file{suffix}. Open with no selection adds all shown files.")

        def browse() -> None:
            chosen = filedialog.askdirectory(title="Choose folder", initialdir=str(folder))
            if chosen:
                refresh(Path(chosen))

        def open_files() -> None:
            selected = list(files_box.curselection())
            chosen = [current_files[index] for index in selected] if selected else list(current_files)
            if not chosen:
                messagebox.showinfo(APP_TITLE, "No supported video files are shown in this folder.")
                return
            result["value"] = (folder, chosen)
            win.destroy()

        def cancel() -> None:
            result["value"] = None
            win.destroy()

        ttk.Button(top, text="Browse...", command=browse).grid(row=0, column=2, sticky="e")
        ttk.Label(root, textvariable=status_var, foreground=C["fg_dim"]).grid(row=1, column=0, sticky="w", pady=(8, 0))

        buttons = ttk.Frame(root)
        buttons.grid(row=3, column=0, sticky="e")
        ttk.Button(buttons, text="Cancel", command=cancel).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(buttons, text="Open", style="Accent.TButton", command=open_files).pack(side=tk.LEFT)

        folder_entry.bind("<Return>", lambda _e: refresh())
        files_box.bind("<Double-1>", lambda _e: open_files())
        win.bind("<Escape>", lambda _e: cancel())
        win.protocol("WM_DELETE_WINDOW", cancel)
        refresh(folder)
        win.wait_window()
        return result["value"]

    def _choose_input_folder(self, initial: str | None = None) -> None:
        folder = filedialog.askdirectory(
            title="Add all videos from folder",
            initialdir=initial or self.prefs.get("last_dir", str(Path.home())),
        )
        if not folder:
            return
        folder_path = Path(folder)
        self.prefs["last_dir"] = str(folder_path)
        save_prefs(self.prefs)
        videos = self._video_files_in_folder(folder_path)
        if not videos:
            messagebox.showinfo(APP_TITLE, "No supported video files were found in that folder.")
            return
        self._add_files(videos)

    def _video_files_in_folder(self, folder: Path) -> list[Path]:
        try:
            return sorted(
                (path for path in folder.iterdir() if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS),
                key=lambda path: path.name.lower(),
            )
        except OSError as exc:
            messagebox.showerror(APP_TITLE, f"Could not read folder:\n{exc}")
            return []

    def _on_dnd_drop(self, event: object) -> None:
        raw: str = getattr(event, "data", "")
        paths = re.findall(r"\{([^}]+)\}|(\S+)", raw)
        flat = [a or b for a, b in paths]
        self._add_files([Path(p) for p in flat if Path(p).is_file()])

    def _add_files(self, paths: list[Path]) -> None:
        existing = {item.path for item in self.batch}
        added = 0
        for path in paths:
            if path.suffix.lower() not in VIDEO_EXTENSIONS:
                self._log(f"Skipped (not a video): {path.name}", tag="warn")
                continue
            if path in existing:
                continue
            item = BatchItem(path=path)
            self.batch.append(item)
            self.tree.insert("", tk.END, iid=str(path),
                             values=(path.name, "—", "—", "—", "—", "queued"))
            existing.add(path)
            added += 1

        if added:
            self._log(f"Added {added} file(s).")
            self._restripe()
            self._update_queue_status()
            for item in self.batch:
                if item.info is None and item.status == "queued":
                    item.status = "probing"
                    self.tree.set(str(item.path), "status", "probing…")
                    threading.Thread(target=self._probe_worker, args=(item,), daemon=True).start()

    def _remove_selected(self) -> None:
        for iid in self.tree.selection():
            self.tree.delete(iid)
            self.batch = [b for b in self.batch if str(b.path) != iid]
        if not self.batch:
            self._reset_thumb()
            self.info_var.set("Add video files to begin.")
            self.estimate_var.set("")
            self._chapter_source_path = None
            self._populate_chapters([])
        self._restripe()
        self._update_queue_status()

    def _clear_files(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.batch.clear()
        self._reset_thumb()
        self.info_var.set("Add video files to begin.")
        self.estimate_var.set("")
        self._chapter_source_path = None
        self._populate_chapters([])
        self._update_queue_status()

    def _move_selected(self, delta: int) -> None:
        sel = set(self.tree.selection())
        if not sel:
            return
        order = list(self.tree.get_children())
        idxs = [i for i, iid in enumerate(order) if iid in sel]
        if delta < 0:
            for i in idxs:
                if i == 0 or order[i - 1] in sel:
                    continue
                order[i - 1], order[i] = order[i], order[i - 1]
        else:
            for i in reversed(idxs):
                if i == len(order) - 1 or order[i + 1] in sel:
                    continue
                order[i + 1], order[i] = order[i], order[i + 1]
        for pos, iid in enumerate(order):
            self.tree.move(iid, "", pos)
        pos_map = {iid: p for p, iid in enumerate(order)}
        self.batch.sort(key=lambda b: pos_map.get(str(b.path), 0))
        self._restripe()

    def _duration_sort_value(self, text: str) -> float:
        if not text or text in {"—", "-"}:
            return -1.0
        try:
            parts = [float(p) for p in text.split(":")]
        except ValueError:
            return -1.0
        total = 0.0
        for part in parts:
            total = total * 60 + part
        return total

    def _resolution_sort_value(self, text: str) -> tuple[int, int, int]:
        match = re.search(r"(\d+)\s*x\s*(\d+)", text.lower())
        if not match:
            return (-1, -1, -1)
        width = int(match.group(1))
        height = int(match.group(2))
        return (width * height, width, height)

    def _tree_sort_value(self, tree: ttk.Treeview, iid: str, column: str) -> object:
        text = str(tree.set(iid, column))
        if column in {"duration", "start", "end"}:
            return self._duration_sort_value(text)
        if column == "resolution":
            return self._resolution_sort_value(text)
        if column in {"chapters", "idx"}:
            try:
                return int(text)
            except ValueError:
                return -1
        if column == "file":
            item = self._item_for_iid(iid)
            return item.path.name.lower() if item else text.lower()
        return text.lower()

    def _set_heading_sort_marker(self, tree: ttk.Treeview, headings: dict[str, str], column: str, descending: bool) -> None:
        marker = " ▼" if descending else " ▲"
        for col, label in headings.items():
            command = (lambda c=col: self._sort_file_tree(c)) if tree is self.tree else (lambda c=col: self._sort_chapter_tree(c))
            tree.heading(col, text=f"{label}{marker if col == column else ''}", command=command)

    def _sync_batch_to_tree_order(self) -> None:
        pos_map = {iid: pos for pos, iid in enumerate(self.tree.get_children())}
        self.batch.sort(key=lambda b: pos_map.get(str(b.path), 0))

    def _sort_file_tree(self, column: str) -> None:
        previous = self._tree_sort
        descending = not previous[1] if previous and previous[0] == column else False
        rows = list(self.tree.get_children())
        rows.sort(key=lambda iid: self._tree_sort_value(self.tree, iid, column), reverse=descending)
        for pos, iid in enumerate(rows):
            self.tree.move(iid, "", pos)
        self._tree_sort = (column, descending)
        self._set_heading_sort_marker(self.tree, FILE_TREE_HEADINGS, column, descending)
        self._sync_batch_to_tree_order()
        self._restripe()

    def _sort_chapter_tree(self, column: str) -> None:
        previous = self._chapter_sort
        descending = not previous[1] if previous and previous[0] == column else False
        rows = list(self.ch_tree.get_children())
        rows.sort(key=lambda iid: self._tree_sort_value(self.ch_tree, iid, column), reverse=descending)
        for pos, iid in enumerate(rows):
            self.ch_tree.move(iid, "", pos)
        self._chapter_sort = (column, descending)
        self._set_heading_sort_marker(self.ch_tree, CHAPTER_TREE_HEADINGS, column, descending)

    def _choose_output_dir(self) -> None:
        d = filedialog.askdirectory(title="Choose output folder",
                                    initialdir=self.output_dir_var.get() or str(Path.home()))
        if d:
            self.output_dir_var.set(d)

    # ------------------------------------------------------------------
    # Context menu / open helpers
    # ------------------------------------------------------------------
    def _item_for_iid(self, iid: str) -> BatchItem | None:
        return next((b for b in self.batch if str(b.path) == iid), None)

    def _on_tree_double(self, _event: object = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        item = self._item_for_iid(sel[-1])
        if item and item.status == "done" and item.output_path and item.output_path.exists():
            open_in_os(item.output_path)
        elif item:
            open_in_os(item.path)

    def _on_tree_right_click(self, event: object) -> None:
        iid = self.tree.identify_row(getattr(event, "y", 0))  # type: ignore[arg-type]
        if iid:
            self.tree.selection_set(iid)
        item = self._item_for_iid(iid) if iid else None

        menu = tk.Menu(self, tearoff=0, bg=C["surface2"], fg=C["fg"],
                       activebackground=C["accent"], activeforeground="#ffffff",
                       bd=0)
        if item:
            menu.add_command(label="Open source file",
                             command=lambda: open_in_os(item.path))
            menu.add_command(label="Reveal source in file manager",
                             command=lambda: reveal_in_os(item.path))
            if item.status == "done" and item.output_path and item.output_path.exists():
                menu.add_separator()
                menu.add_command(label="Open output file",
                                 command=lambda: open_in_os(item.output_path))  # type: ignore[arg-type]
                menu.add_command(label="Reveal output in file manager",
                                 command=lambda: reveal_in_os(item.output_path))  # type: ignore[arg-type]
            menu.add_separator()
            menu.add_command(label="Rescan this file",
                             command=lambda: self._rescan([item]))
            menu.add_command(label="Rescan selected", command=self._rescan_selected)
            menu.add_separator()
            menu.add_command(label="Remove from queue", command=self._remove_selected)
        else:
            menu.add_command(label="Add files…", command=self._choose_files)
            menu.add_command(label="Add folder…", command=self._choose_input_folder)
            menu.add_command(label="Rescan all files", command=self._rescan_all)
            menu.add_command(label="Clear queue", command=self._clear_files)
        try:
            menu.tk_popup(getattr(event, "x_root", 0), getattr(event, "y_root", 0))
        finally:
            menu.grab_release()

    def _open_output_folder(self) -> None:
        target = self._last_output_dir
        if target and target.exists():
            open_in_os(target)

    # ------------------------------------------------------------------
    # Help / About
    # ------------------------------------------------------------------
    def _show_help(self) -> None:
        win = tk.Toplevel(self)
        win.title(f"{APP_TITLE} — User Guide")
        win.configure(bg=C["bg"])
        win.geometry("660x580")
        win.transient(self)

        frame = ttk.Frame(win, padding=12)
        frame.pack(fill=tk.BOTH, expand=True)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        txt = tk.Text(
            frame, wrap=tk.WORD,
            bg=C["surface"], fg=C["fg"], insertbackground=C["fg"],
            relief=tk.FLAT, borderwidth=0, padx=12, pady=10,
            font=("Segoe UI", 10),
        )
        sb = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        txt.insert("1.0", HELP_TEXT)
        txt.configure(state=tk.DISABLED)

        btns = ttk.Frame(frame)
        btns.grid(row=1, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(btns, text="Save to File…", command=self._save_help_file).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(btns, text="Close", command=win.destroy).pack(side=tk.LEFT)

    def _show_shortcuts(self) -> None:
        messagebox.showinfo(
            f"{APP_TITLE} — Keyboard Shortcuts",
            "Ctrl+O   Add files\n"
            "Ctrl+R   Run / fix\n"
            "Esc      Cancel the current job\n"
            "Ctrl+L   Clear the log\n\n"
            "Double-click a finished file to open it.\n"
            "Double-click a chapter to play it.\n"
            "Right-click a file for more actions.",
        )

    def _show_about(self) -> None:
        ffplay_state = "available" if _tool_exists(FFPLAY) else "not found (chapter playback limited)"
        dnd_state = "enabled" if _DND_AVAILABLE else "not installed"
        messagebox.showinfo(
            f"About {APP_NAME}",
            f"{APP_TITLE}\n\n"
            "A dark-themed FFmpeg front-end for correcting stretched or squeezed "
            "video, in batch, with chapter tools.\n\n"
            f"ffmpeg:  {FFMPEG}\n"
            f"ffprobe: {FFPROBE}\n"
            f"ffplay:  {ffplay_state}\n"
            f"Drag-and-drop: {dnd_state}\n\n"
            "See Help > User Guide for usage.",
        )

    def _save_help_file(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Save help file",
            defaultextension=".txt",
            initialfile="AspectForge_Help.txt",
            filetypes=[("Text file", "*.txt"), ("Markdown", "*.md"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            Path(path).write_text(HELP_TEXT, encoding="utf-8")
            self._log(f"Saved help file: {path}", tag="success")
            if messagebox.askyesno(APP_TITLE, "Help file saved.\nOpen it now?"):
                open_in_os(Path(path))
        except Exception as exc:
            messagebox.showerror(APP_TITLE, f"Could not save help file:\n{exc}")

    # ------------------------------------------------------------------
    # Tree selection → thumbnail + info + estimate
    # ------------------------------------------------------------------
    def _on_tree_select(self, _event: object = None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        iid = sel[-1]
        item = self._item_for_iid(iid)
        if not item:
            return
        if item.info:
            self.info_var.set(item.info.summary)
            self._chapter_source_path = item.path
            self._populate_chapters(item.info.chapters)
            self._refresh_estimate()
            threading.Thread(target=self._load_thumb, args=(item.path,), daemon=True).start()
        else:
            self.info_var.set(f"{item.path.name}\n(still probing…)")
            self.estimate_var.set("")
            self._chapter_source_path = None
            self._populate_chapters([])

    def _selected_item(self) -> BatchItem | None:
        sel = self.tree.selection()
        if not sel:
            return None
        return self._item_for_iid(sel[-1])

    def _refresh_estimate(self) -> None:
        # Can be triggered by var traces / _on_mode_changed before the tree exists.
        if not hasattr(self, "tree"):
            return
        item = self._selected_item()
        if not item or not item.info:
            self.estimate_var.set("")
            return
        if self.chapters_only_var.get():
            self.estimate_var.set("Est. output: ≈ source size (chapters only)")
            return
        mode = self.mode_var.get()
        try:
            ratio = parse_ratio(self.custom_ratio_var.get())
        except ValueError:
            self.estimate_var.set("")
            return
        crf = self._crf_value()
        target_codec = choice_key(self.target_codec_var.get(), VIDEO_CODEC_LABELS, "auto_h264")
        upscale = choice_key(self.upscale_var.get(), UPSCALE_LABELS, "none")
        est = estimate_output_size(item.info, ratio, mode,
                                   self.convert_to_mp4_var.get(), crf, upscale)
        if est is None:
            self.estimate_var.set("")
        elif mode == "metadata" and target_codec == "auto_h264" and upscale == "none":
            self.estimate_var.set("Est. output: ≈ source size (no re-encode)")
        else:
            self.estimate_var.set(f"Est. output: ~{format_size(est)}  (rough)")

    def _populate_chapters(self, chapters: list[dict]) -> None:
        self._current_chapters = list(chapters)
        self._chapter_sort = None
        for col, heading in CHAPTER_TREE_HEADINGS.items():
            self.ch_tree.heading(col, text=heading, command=lambda c=col: self._sort_chapter_tree(c))
        self.ch_tree.delete(*self.ch_tree.get_children())
        if chapters:
            self.ch_none_label.grid_remove()
            self.ch_tree.grid()
            for ch in chapters:
                dur = ch["end"] - ch["start"]
                self.ch_tree.insert("", tk.END, values=(
                    ch["index"],
                    ch["title"],
                    format_time(ch["start"]),
                    format_time(ch["end"]),
                    format_time(dur),
                ))
            # Enable the play button only when we know which file these belong to.
            state = tk.NORMAL if self._chapter_source_path else tk.DISABLED
            self.play_ch_btn.configure(state=state)
        else:
            self.ch_tree.grid_remove()
            self.ch_none_label.grid(row=0, column=0, sticky="w")
            self.play_ch_btn.configure(state=tk.DISABLED)

    def _on_chapter_select(self, _event: object = None) -> None:
        # Keep the play button enabled state in step with the selection.
        if self._current_chapters and self._chapter_source_path and self.ch_tree.selection():
            self.play_ch_btn.configure(state=tk.NORMAL)

    def _selected_chapter(self) -> dict | None:
        sel = self.ch_tree.selection()
        if not sel:
            return None
        try:
            chapter_index = int(self.ch_tree.set(sel[0], "idx"))
        except ValueError:
            return None
        return next((chapter for chapter in self._current_chapters if chapter["index"] == chapter_index), None)

    def _on_chapter_right_click(self, event: object) -> None:
        if not self._chapter_source_path or not self._current_chapters:
            return
        iid = self.ch_tree.identify_row(getattr(event, "y", 0))  # type: ignore[arg-type]
        if iid:
            self.ch_tree.selection_set(iid)
        else:
            return
        menu = tk.Menu(self, tearoff=0, bg=C["surface2"], fg=C["fg"],
                       activebackground=C["accent"], activeforeground="#ffffff", bd=0)
        menu.add_command(label="▶  Play chapter (preview)",
                         command=lambda: self._play_selected_chapter(seekable=False))
        menu.add_command(label="▶  Play from chapter (seekable)",
                         command=lambda: self._play_selected_chapter(seekable=True))
        menu.add_separator()
        menu.add_command(label="Copy chapter start time",
                         command=self._copy_chapter_start)
        try:
            menu.tk_popup(getattr(event, "x_root", 0), getattr(event, "y_root", 0))
        finally:
            menu.grab_release()

    def _copy_chapter_start(self) -> None:
        ch = self._selected_chapter()
        if not ch:
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(format_time(ch["start"]))
        except Exception:
            pass

    def _play_selected_chapter(self, seekable: bool = False) -> None:
        if not self._chapter_source_path or not self._current_chapters:
            messagebox.showinfo(APP_TITLE,
                "Select a file with chapters, then pick a chapter to play.")
            return
        ch = self._selected_chapter()
        if not ch:
            messagebox.showinfo(APP_TITLE, "Select a chapter in the list first.")
            return
        duration = max(0.0, ch["end"] - ch["start"])
        # Seekable mode plays the whole remainder of the file (cap=False) so the
        # ffplay window can scrub past the chapter; preview mode caps to the chapter.
        played = play_media(self._chapter_source_path, ch["start"], duration,
                            cap=not seekable)
        if played:
            extra = "  (seekable — click the window or use ←/→, ↑/↓)" if seekable else ""
            self._log(
                f"▶ Playing chapter {ch['index']}: {ch['title']}  "
                f"({format_time(ch['start'])}–{format_time(ch['end'])}){extra}",
                tag="dim",
            )
        else:
            self._log(
                "ffplay not found — opened the file in your default player "
                "(can't seek to the chapter start).", tag="warn")
            messagebox.showinfo(APP_TITLE,
                "ffplay (part of FFmpeg) wasn't found, so the chapter couldn't be "
                "played from its start.\n\nThe file was opened in your default "
                "player instead. Install ffplay to enable chapter seeking.")

    # ------------------------------------------------------------------
    # Rescan / re-probe
    # ------------------------------------------------------------------
    def _rescan(self, items: list[BatchItem]) -> None:
        targets = [i for i in items if i is not None]
        if not targets:
            messagebox.showinfo(APP_TITLE, "No files to rescan.")
            return
        for item in targets:
            item.info = None
            item.message = ""
            item.status = "probing"
            for col in ("resolution", "codec", "duration", "chapters"):
                self.tree.set(str(item.path), col, "—")
            self.tree.set(str(item.path), "status", "probing…")
            threading.Thread(target=self._probe_worker, args=(item,), daemon=True).start()
        self._log(f"Rescanning {len(targets)} file(s)…")
        self._restripe()
        self._update_queue_status()

    def _rescan_all(self) -> None:
        self._rescan(list(self.batch))

    def _rescan_selected(self) -> None:
        items = [self._item_for_iid(i) for i in self.tree.selection()]
        items = [i for i in items if i is not None]
        if not items:
            messagebox.showinfo(APP_TITLE, "Select one or more files to rescan.")
            return
        self._rescan(items)

    def _rescan_selected_or_all(self) -> None:
        """Rescan button: rescan the selection if any, otherwise the whole queue."""
        if self.tree.selection():
            self._rescan_selected()
        else:
            self._rescan_all()

    def _detect_ratio(self) -> None:
        item = self._selected_item()
        if not item or not item.info:
            messagebox.showinfo(APP_TITLE, "Select a probed file first, then press Detect.")
            return
        info = item.info
        label, ratio = snap_to_common_ratio(info.pixel_ratio)
        self.custom_ratio_var.set(label)
        # Reflect in preset dropdown if it matches a known preset value
        for preset_name, preset_value in ASPECT_PRESETS.items():
            if preset_value == label:
                self.preset_var.set(preset_name)
                break
        else:
            self.preset_var.set("Custom")
        self._log(
            f"Detected pixel ratio {info.width}:{info.height} "
            f"(~{info.pixel_ratio:.3f}) → snapped to {label}.  "
            f"Current DAR tag: {info.display_aspect}.",
            tag="dim",
        )
        self._refresh_estimate()

    def _load_thumb(self, path: Path) -> None:
        data = extract_thumbnail(path)
        self.events.put(("thumb", data))

    def _reset_thumb(self) -> None:
        self.thumb_label.configure(image="", text="No preview")
        self._thumb_image = None

    # ------------------------------------------------------------------
    # Probing worker
    # ------------------------------------------------------------------
    def _probe_worker(self, item: BatchItem) -> None:
        try:
            info = probe_video(item.path)
            item.info = info
            item.status = "ready"
            self.events.put(("probe_done", item))
        except Exception as exc:
            item.status = "error"
            item.message = str(exc)
            self.events.put(("probe_error", item))

    # ------------------------------------------------------------------
    # Fix
    # ------------------------------------------------------------------
    def _crf_value(self) -> int:
        try:
            return max(0, min(51, int(float(self.crf_var.get()))))
        except (ValueError, TypeError):
            return 18

    def _start_fix(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        # Only run files that probed successfully (have info).
        ready = [b for b in self.batch if b.info is not None and b.status in ("ready", "done", "error")]
        skipped = [b for b in self.batch if b.info is None]
        if not ready:
            messagebox.showinfo(APP_TITLE,
                "No probed files ready to process.\n"
                "Add at least one valid video file (and wait for probing to finish).")
            return
        if skipped:
            self._log(f"{len(skipped)} file(s) skipped (failed to probe).", tag="warn")

        chapters_only   = self.chapters_only_var.get()
        remove_chapters = self.remove_chapters_var.get() or chapters_only
        convert_to_mp4  = self.convert_to_mp4_var.get()
        out_dir         = Path(self.output_dir_var.get().strip()) if self.output_dir_var.get().strip() else None
        ratio_label     = self.custom_ratio_var.get().strip() or self.preset_var.get()

        ratio = Fraction(1)
        if not chapters_only:
            try:
                ratio = parse_ratio(self.custom_ratio_var.get())
            except ValueError as exc:
                messagebox.showerror(APP_TITLE, str(exc))
                return

        mode            = "chapters_only" if chapters_only else self.mode_var.get()
        metadata_target = self.metadata_target_var.get()
        crf             = self._crf_value()
        preset          = self.preset_speed_var.get()
        target_codec    = choice_key(self.target_codec_var.get(), VIDEO_CODEC_LABELS, "auto_h264")
        upscale         = choice_key(self.upscale_var.get(), UPSCALE_LABELS, "none")
        if chapters_only:
            target_codec = "auto_h264"
            upscale = "none"

        for item in ready:
            assert item.info is not None
            base = default_output_path(item.path, ratio_label, mode, metadata_target, convert_to_mp4, remove_chapters)
            item.output_path = (out_dir / base.name) if out_dir else base
            item.status = "queued"
            self.tree.set(str(item.path), "status", "queued")
        self._restripe()

        self._last_output_dir = out_dir or ready[0].output_path.parent  # type: ignore[union-attr]
        self.progress_var.set(0)
        self.overall_var.set(0)
        self.status_var.set("Starting…")
        self._start_time = time.monotonic()
        self.start_btn.configure(state=tk.DISABLED)
        self.cancel_btn.configure(state=tk.NORMAL)
        self.open_out_btn.configure(state=tk.DISABLED)
        self._log("─" * 60, tag="dim")
        if chapters_only:
            self._log(f"Batch: {len(ready)} file(s)  •  mode: strip chapters only")
        else:
            op = "fix aspect + strip chapters" if remove_chapters else "fix aspect"
            self._log(f"Batch: {len(ready)} file(s)  •  mode: {mode}  •  op: {op}  •  target: {ratio_for_ffmpeg(ratio)}")

        # Total duration for duration-weighted overall progress.
        total_duration = sum(max(0.0, b.info.duration) for b in ready if b.info) or float(len(ready))

        self.worker = threading.Thread(
            target=self._fix_batch_worker,
            args=(ready, ratio, mode, metadata_target, convert_to_mp4, crf, preset,
                  target_codec, upscale, remove_chapters, chapters_only, total_duration),
            daemon=True,
        )
        self.worker.start()

    def _cancel_fix(self) -> None:
        if self.process and self.process.poll() is None:
            kill_process(self.process)
            self.status_var.set("Cancelling…")
            self._log("Cancel requested.", tag="warn")

    def _fix_batch_worker(
        self,
        items: list[BatchItem],
        ratio: Fraction,
        mode: str,
        metadata_target: str,
        convert_to_mp4: bool,
        crf: int,
        preset: str,
        target_codec: str,
        upscale: str,
        remove_chapters: bool = False,
        chapters_only: bool = False,
        total_duration: float = 0.0,
    ) -> None:
        done_duration = 0.0
        for idx, item in enumerate(items):
            assert item.info is not None
            assert item.output_path is not None
            self.events.put(("batch_start", (idx, len(items), item)))
            item_dur = max(0.0, item.info.duration)
            try:
                item.output_path.parent.mkdir(parents=True, exist_ok=True)

                if chapters_only:
                    command = build_chapters_only_command(item.info, item.output_path, convert_to_mp4, crf, preset, target_codec, upscale)
                elif remove_chapters:
                    command = build_aspect_and_strip_chapters_command(
                        item.info, item.output_path,
                        ratio, mode, metadata_target, convert_to_mp4, crf, preset, target_codec, upscale,
                    )
                else:
                    command = build_ffmpeg_command(
                        item.info, item.output_path,
                        ratio, mode, metadata_target, convert_to_mp4, crf, preset, target_codec, upscale,
                    )

                self.events.put(("log_cmd", " ".join(
                    f'"{p}"' if " " in p else p for p in command
                )))

                popen_kwargs: dict = dict(
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True, encoding="utf-8", errors="replace",
                    creationflags=CREATE_NO_WINDOW,
                )
                if sys.platform != "win32":
                    popen_kwargs["start_new_session"] = True

                self.process = subprocess.Popen(command, **popen_kwargs)
                time_re = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
                assert self.process.stdout is not None

                for line in self.process.stdout:
                    clean = line.strip()
                    if clean:
                        self.events.put(("log", clean))
                        m = time_re.search(clean)
                        if m and item_dur > 0:
                            h, mn, s = m.groups()
                            elapsed = int(h)*3600 + int(mn)*60 + float(s)
                            pct = min(99.0, elapsed / item_dur * 100)
                            self.events.put(("progress", pct))
                            if total_duration > 0:
                                overall = min(99.0, (done_duration + min(elapsed, item_dur)) / total_duration * 100)
                                self.events.put(("overall", overall))
                            self.events.put(("status",
                                f"[{idx+1}/{len(items)}] {item.path.name}  "
                                f"{format_time(elapsed)} / {format_time(item_dur)}"
                            ))

                rc = self.process.wait()
                self.process = None
                done_duration += item_dur
                if total_duration > 0:
                    self.events.put(("overall", min(99.0, done_duration / total_duration * 100)))
                if rc == 0:
                    item.status = "done"
                    self.events.put(("item_done", item))
                else:
                    item.status = "error"
                    item.message = f"FFmpeg exited with code {rc}"
                    self.events.put(("item_error", item))

            except Exception as exc:
                self.process = None
                done_duration += item_dur
                item.status = "error"
                item.message = str(exc)
                self.events.put(("item_error", item))

        self.events.put(("batch_done", items))

    # ------------------------------------------------------------------
    # Event drain
    # ------------------------------------------------------------------
    def _drain_events(self) -> None:
        try:
            while True:
                event, payload = self.events.get_nowait()

                if event == "probe_done":
                    item: BatchItem = payload  # type: ignore[assignment]
                    assert item.info is not None
                    self.tree.set(str(item.path), "resolution", item.info.resolution_label)
                    self.tree.set(str(item.path), "codec",      item.info.codec)
                    self.tree.set(str(item.path), "duration",   format_time(item.info.duration))
                    self.tree.set(str(item.path), "chapters",   str(len(item.info.chapters)))
                    self.tree.set(str(item.path), "status",     "ready")
                    self._log(f"Probed: {item.path.name}  {item.info.summary}", tag="dim")
                    self._update_queue_status()
                    if str(item.path) in self.tree.selection():
                        self._on_tree_select()

                elif event == "probe_error":
                    item = payload  # type: ignore[assignment]
                    self.tree.set(str(item.path), "status", "error")
                    self._restripe()
                    self._log(f"Probe failed: {item.path.name} — {item.message}", tag="error")

                elif event == "thumb":
                    self._display_thumb(payload)  # type: ignore[arg-type]

                elif event == "batch_start":
                    idx, total, item = payload  # type: ignore[misc]
                    self.tree.set(str(item.path), "status", "processing")
                    self.status_var.set(f"[{idx+1}/{total}] {item.path.name}")
                    self.progress_var.set(0)

                elif event == "log":
                    self._log(str(payload))

                elif event == "log_cmd":
                    self._log(str(payload), tag="cmd")

                elif event == "status":
                    self.status_var.set(str(payload))

                elif event == "progress":
                    self.progress_var.set(float(payload))

                elif event == "overall":
                    self.overall_var.set(float(payload))

                elif event == "item_done":
                    item = payload  # type: ignore[assignment]
                    self.tree.set(str(item.path), "status", "✓ done")
                    self._restripe()
                    assert item.output_path is not None
                    size = format_size(item.output_path.stat().st_size) if item.output_path.exists() else "?"
                    self._log(f"✓ Saved: {item.output_path}  ({size})", tag="success")

                elif event == "item_error":
                    item = payload  # type: ignore[assignment]
                    self.tree.set(str(item.path), "status", "✗ error")
                    self._restripe()
                    self._log(f"✗ Error: {item.path.name} — {item.message}", tag="error")

                elif event == "batch_done":
                    items: list[BatchItem] = payload  # type: ignore[assignment]
                    done_count  = sum(1 for b in items if b.status == "done")
                    error_count = sum(1 for b in items if b.status == "error")
                    elapsed = time.monotonic() - self._start_time
                    self.progress_var.set(100)
                    self.overall_var.set(100)
                    self.status_var.set(
                        f"Batch complete — {done_count} succeeded, {error_count} failed  "
                        f"({format_time(elapsed)} elapsed)"
                    )
                    self.start_btn.configure(state=tk.NORMAL)
                    self.cancel_btn.configure(state=tk.DISABLED)
                    if self._last_output_dir and self._last_output_dir.exists():
                        self.open_out_btn.configure(state=tk.NORMAL)
                    self._log("─" * 60, tag="dim")
                    self._log(
                        f"Finished: {done_count}/{len(items)} succeeded in {format_time(elapsed)}.",
                        tag="success" if not error_count else "warn",
                    )
                    if error_count:
                        messagebox.showwarning(APP_TITLE,
                            f"{done_count} file(s) fixed successfully.\n"
                            f"{error_count} file(s) had errors — check the log.")
                    else:
                        messagebox.showinfo(APP_TITLE,
                            f"All {done_count} file(s) fixed successfully!")

        except queue.Empty:
            pass
        self.after(80, self._drain_events)

    # ------------------------------------------------------------------
    # Timer tick
    # ------------------------------------------------------------------
    def _tick_elapsed(self) -> None:
        if self.worker and self.worker.is_alive() and self._start_time:
            elapsed = time.monotonic() - self._start_time
            self.elapsed_var.set(f"Elapsed: {format_time(elapsed)}")
        else:
            self.elapsed_var.set("")
        self.after(500, self._tick_elapsed)

    # ------------------------------------------------------------------
    # UI helpers
    # ------------------------------------------------------------------
    def _restripe(self) -> None:
        for i, iid in enumerate(self.tree.get_children()):
            item = self._item_for_iid(iid)
            base = "oddrow" if i % 2 else "evenrow"
            tags: tuple[str, ...] = (base,)
            if item:
                if item.status == "done":
                    tags = (base, "donerow")
                elif item.status == "error":
                    tags = (base, "errorrow")
            self.tree.item(iid, tags=tags)

    def _update_queue_status(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        n = len(self.batch)
        if n == 0:
            self.status_var.set("Ready")
            return
        ready = sum(1 for b in self.batch if b.info is not None)
        probing = sum(1 for b in self.batch if b.status == "probing")
        msg = f"{n} file(s) in queue — {ready} ready"
        if probing:
            msg += f", {probing} probing…"
        self.status_var.set(msg)

    def _on_ratio_preset(self, _event: object = None) -> None:
        value = ASPECT_PRESETS.get(self.preset_var.get(), "")
        if value:
            self.custom_ratio_var.set(value)
        self._refresh_estimate()

    def _on_mode_changed(self) -> None:
        is_meta = self.mode_var.get() == "metadata"
        state = tk.NORMAL if is_meta else tk.DISABLED
        for btn in getattr(self, "_meta_buttons", []):
            btn.configure(state=state)
        self._update_run_button_label()
        self._refresh_estimate()

    def _on_chapter_options_changed(self) -> None:
        # In "chapters only" mode the aspect controls are ignored — grey them out.
        disable_aspect = self.chapters_only_var.get()
        state = tk.DISABLED if disable_aspect else tk.NORMAL
        for w in self._aspect_widgets:
            try:
                w.configure(state=state)
            except tk.TclError:
                pass
        # Metadata-target buttons follow both chapter mode and the aspect mode.
        if disable_aspect:
            for btn in getattr(self, "_meta_buttons", []):
                btn.configure(state=tk.DISABLED)
        else:
            self._on_mode_changed()
        self._update_run_button_label()
        self._refresh_estimate()

    def _update_run_button_label(self) -> None:
        ch_only = self.chapters_only_var.get()
        strip   = self.remove_chapters_var.get()
        if ch_only:
            label = "▶  Strip Chapters Only"
        elif strip:
            label = "▶  Fix Aspect + Strip Chapters"
        else:
            label = "▶  Fix Aspect Ratio"
        if hasattr(self, "start_btn"):
            self.start_btn.configure(text=label)

    def _log(self, text: str, tag: str = "") -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, f"{text}\n", tag or ())
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.delete("1.0", tk.END)
        self.log.configure(state=tk.DISABLED)

    def _display_thumb(self, data: bytes | None) -> None:
        if not data:
            self._reset_thumb()
            return
        try:
            # tk.PhotoImage needs base64-encoded data, not raw PNG bytes.
            img = tk.PhotoImage(data=base64.b64encode(data).decode("ascii"))
            self._thumb_image = img
            self.thumb_label.configure(image=img, text="")
        except Exception:
            self._reset_thumb()

    # ------------------------------------------------------------------
    # Persistence / shutdown
    # ------------------------------------------------------------------
    def _collect_prefs(self) -> dict:
        prefs = dict(self.prefs)
        prefs.update({
            "preset":          self.preset_var.get(),
            "custom_ratio":    self.custom_ratio_var.get(),
            "mode":            self.mode_var.get(),
            "metadata_target": self.metadata_target_var.get(),
            "convert_to_mp4":  self.convert_to_mp4_var.get(),
            "crf":             self.crf_var.get(),
            "speed":           self.preset_speed_var.get(),
            "target_codec":    choice_key(self.target_codec_var.get(), VIDEO_CODEC_LABELS, "auto_h264"),
            "upscale":         choice_key(self.upscale_var.get(), UPSCALE_LABELS, "none"),
            "output_dir":      self.output_dir_var.get(),
            "remove_chapters": self.remove_chapters_var.get(),
            "chapters_only":   self.chapters_only_var.get(),
            "geometry":        self.winfo_geometry(),
        })
        return prefs

    def _on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno(
                APP_TITLE,
                "A batch is still processing.\n"
                "Quit anyway? The current FFmpeg job will be cancelled."
            ):
                return
            if self.process and self.process.poll() is None:
                kill_process(self.process)
        save_prefs(self._collect_prefs())
        self.destroy()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    missing = [
        name for name, path in (("ffmpeg", FFMPEG), ("ffprobe", FFPROBE))
        if not shutil.which(path) and not Path(path).exists()
    ]
    if missing:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            APP_TITLE,
            f"Missing: {', '.join(missing)}\n\n"
            "Install FFmpeg and ensure ffmpeg and ffprobe are on your PATH,\n"
            "or place them beside this script.",
        )
        root.destroy()
        return

    app = AspectForgeApp()
    app.mainloop()


if __name__ == "__main__":
    main()

