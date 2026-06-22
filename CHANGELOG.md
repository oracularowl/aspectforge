# Changelog

All notable changes to AspectForge are documented here. This project adheres to
[Semantic Versioning](https://semver.org/).

## [1.0.0] — 2026-06-22

First public release of AspectForge. This consolidates the full development line
(internally versioned through 2.9) into a polished, renamed, and documented
release. The sections below preserve the history of how the tool grew.

### Highlights

- Two repair strategies: a fast, lossless metadata fix (DAR/SAR) and full
  re-encode modes (pad, crop, stretch).
- Batch processing with per-file and duration-weighted overall progress.
- Ratio detection that snaps to the nearest standard ratio, plus custom ratios.
- Output codec selection (software H.264/H.265 and common GPU encoders) and
  optional upscaling to 720p–2160p or 2× while preserving the corrected ratio.
- Chapter inspection, seekable playback via `ffplay`, and chapter stripping
  (including a fast stream-copy "strip chapters only" mode).
- Dark theme, drag-and-drop, first-frame thumbnails, live size estimates,
  sortable lists, persistent settings, and keyboard shortcuts.
- Cross-platform tool discovery (script directory, `PATH`, PyInstaller bundles,
  and the Windows App Paths registry).
- Pre-built, self-contained binaries for Windows, macOS, and Linux, produced by
  a GitHub Actions workflow and attached to each tagged release.

### Development history

**2.9** — App-controlled Add Files picker so Cancel behaves normally; choosing
Open with nothing selected imports all supported videos from the folder.

**2.8** — Add Files with no selection auto-imports every supported video from the
remembered folder.

**2.7** — Explicit Add Folder actions in the File menu and the file-list toolbar.

**2.6** — All file-queue and chapter-list columns are sortable.

**2.5** — Target video-codec dropdown for re-encode paths; upscale option
(720p/1080p/1440p/2160p/2×) that preserves the corrected ratio; metadata fixes
re-encode automatically when a codec or upscale choice requires rebuilding pixels.

**2.4** — Adopted the batch UI (dark theme, file queue, chapter list,
strip-chapters-only mode, output-folder selection, rescanning, settings
persistence, `ffplay` previews); safer WMV/ASF chapter removal when converting to
MP4; more robust chapter-strip command construction; metadata-target validation.

**2.3** — Rescan files; chapter right-click menu; seekable `ffplay` chapter
playback (click to jump, arrow keys to seek).

**2.2** — Play a selected chapter from its start; full menu bar; in-app User Guide
and exportable help file; `ffplay` discovery for preview playback.

**2.1** — Duration-weighted overall progress bar; Detect button for real pixel
ratio; live estimated output size; open/reveal output; queue reordering; full
settings persistence; frame-rate probing; zebra-striped file list.

**2.0** — Full dark theme; batch processing; drag-and-drop; thumbnail preview;
tooltips; audio-stream info; remembered directories; keyboard shortcuts; numerous
filter and path-resolution fixes.

**1.0–1.3** — Original s