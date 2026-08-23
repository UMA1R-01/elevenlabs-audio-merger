# Audio Merger

A tool for stitching sequential TTS clips (built with ElevenLabs output in mind) into one continuous, natural-sounding audio track. It trims silence and breath sounds at each clip boundary, crossfades the cuts, and nudges loudness so consecutive clips match, instead of just concatenating files with a hard cut between them.

Ships as both a desktop GUI and a CLI, sharing the same processing pipeline.

## Why this exists

TTS services like ElevenLabs generate long narration as separate clips (per paragraph, per chapter, etc.). Simply concatenating those files back to back produces audible seams: leftover silence, breath/exhale noise trailing into the next clip, abrupt volume jumps, and clicky cuts. Audio Merger analyzes each boundary and smooths it out before stitching, so the result sounds like one continuous take.

## Key features

- **Silence trimming** at the head and tail of every clip, based on each clip's own peak loudness (not a fixed threshold).
- **Exhale/breath detection** near the end of a clip: it walks backward from the trailing silence point looking for a noise-like run (high zero-crossing rate, high spectral flatness) and trims it if it looks like a breath rather than speech.
- **Zero-crossing-aligned cuts** so trims don't introduce a click.
- **Equal-power fades** (raised-cosine) at every cut.
- **Automatic loudness matching**: measures the trailing loudness of one clip and the leading loudness of the next, then applies a short gain ramp (capped in dB) so volume doesn't jump at the join.
- **Configurable silent gap** inserted between clips.
- Processing is bounded to the first/last N seconds of each clip (10s by default); the middle of every clip is copied through byte-for-byte, so long clips aren't needlessly reprocessed.
- **Dry-run mode** to analyze and print a report without writing audio, for fast threshold tuning.
- **Boundary preview clips**: writes a short audio snippet (tail of clip A + gap + head of clip B) around each join, so you can spot-check every cut without listening to the whole file.
- **Per-run text report** listing exactly what was trimmed at each boundary.
- Reads any container ffmpeg supports (mp3, wav, m4a, aac, flac, ogg, wma) and writes mp3, wav, m4a/aac, or flac, chosen by the output file's extension.

## Tech stack

- **Python 3** (uses `list[Path]`-style built-in generics, so 3.9+)
- **NumPy** for the frame-level DSP (RMS, zero-crossing rate, spectral flatness via FFT)
- **ffmpeg / ffprobe** (external, via subprocess) for decoding/encoding every audio container and for probing sample rate/channels
- **Tkinter** (standard library) for the GUI
- No audio ever touches disk as an intermediate file: ffmpeg streams raw float32 PCM in and out over pipes.

## Requirements

- Python 3.9+
- [ffmpeg and ffprobe](https://ffmpeg.org/download.html) on your `PATH`
- The Python packages in `requirements.txt` (just NumPy)

## Installation

### Windows: installer (recommended)

Download `AudioMerger-Setup-vX.Y.Z.exe` from the [latest release](https://github.com/UMA1R-01/elevenlabs-audio-merger/releases/latest) and run it. It installs Audio Merger with a Start Menu entry and an uninstaller, no Python required. You still need ffmpeg on your PATH (see below).

If you'd rather not install anything, `elevenlabs-audio-merger-vX.Y.Z-windows-x64.zip` in the same release has a portable `AudioMerger.exe` you can just unzip and run.

### From source (any OS)

```bash
git clone https://github.com/UMA1R-01/elevenlabs-audio-merger.git
cd elevenlabs-audio-merger
pip install -r requirements.txt
```

Make sure `ffmpeg` and `ffprobe` are installed and on your `PATH`. Check with:

```bash
ffmpeg -version
ffprobe -version
```

On Windows, get a build from [gyan.dev](https://www.gyan.dev/ffmpeg/builds/) and add its `bin` folder to `PATH`. On macOS, `brew install ffmpeg`. On Linux, use your package manager (`apt install ffmpeg`, etc.).

## Usage

### GUI

Run with no arguments to launch the desktop app:

```bash
python audio_merger.py
```

Add clips (either individual files or a whole folder, sorted in natural order so `clip_2` comes before `clip_10`), reorder them if needed, set an output folder and file name, adjust gap/fade/bitrate, then click **Merge**. **Preview Boundaries...** runs the same analysis and writes short before/after clips around each join without producing the full merged file, so you can check the cuts first.

<img src="assets/gui-empty.png" alt="Audio Merger GUI, empty state" width="600">

Below: three clips loaded and merged, with the per-clip trim log and completion dialog.

<img src="assets/gui-merge-done.png" alt="Audio Merger GUI after a merge" width="600">

### CLI

Merge every audio file in a folder, in natural sort order:

```bash
python audio_merger.py clips/ -o output/episode.mp3
```

Or drive it from an explicit manifest (one path per line, `#` for comments, relative to the manifest's own folder):

```bash
python audio_merger.py manifest.txt -o output/episode.mp3
```

```
# manifest.txt
intro.mp3
chapter_01.mp3
chapter_02.mp3
# chapter_03.mp3   -- skip this one for now
outro.mp3
```

Tune the boundary behavior:

```bash
python audio_merger.py clips/ -o output/episode.mp3 --gap-ms 400 --fade-ms 30 --bitrate 320k
```

Analyze without writing the merged file, to tune thresholds quickly:

```bash
python audio_merger.py clips/ -o output/episode.mp3 --dry-run
```

Write short preview clips around every boundary so you can spot-check the joins:

```bash
python audio_merger.py clips/ -o output/episode.mp3 --preview-dir previews/
```

Every run (unless `--no-report` is passed) writes a `<output>.report.txt` sidecar next to the merged file:

```
[1/3] chapter_01.mp3: tail trimmed 180ms, exhale trimmed (240ms)
[2/3] chapter_02.mp3: tail trimmed 95ms, lead-in trimmed 60ms, gain nudge -1.2 dB over 900ms
[3/3] chapter_03.mp3: tail trimmed 210ms, lead-in trimmed 40ms

Total duration: 14.3 min
```

### CLI options

| Flag | Default | Meaning |
|---|---|---|
| `-o, --output` | *(required)* | Output file; extension picks the codec (mp3/wav/m4a/aac/flac) |
| `--window-s` | 10 | Seconds at the start/end of each clip eligible for trimming/fading |
| `--gap-ms` | 600 | Silence inserted between clips |
| `--fade-ms` | 20 | Fade-in/out length at each cut |
| `--gain-ramp-s` | 1.2 | How long the loudness-matching nudge tapers off |
| `--max-gain-db` | 3 | Cap on the start-of-clip loudness nudge |
| `--silence-below-peak-db` | 40 | dB below a clip's own peak considered silence |
| `--exhale-search-s` | 2.5 | How far back from the trailing silence point to look for a breath sound |
| `--bitrate` | 256k | Bitrate for lossy output formats |
| `--dry-run` | off | Analyze and report only, skip writing audio |
| `--preview-dir` | none | Write a boundary preview clip per join into this folder |
| `--no-report` | off | Skip writing the `.report.txt` sidecar |

Run `python audio_merger.py --help` for the full list, including the exhale-detection tuning knobs (`--exhale-min-ms`, `--exhale-max-ms`, `--exhale-zcr-thresh`, `--exhale-flatness-thresh`) and frame analysis settings (`--frame-ms`, `--hop-ms`).

## Building the Windows installer

The release installer is built in two steps: [PyInstaller](https://pyinstaller.org/) freezes the script into a standalone exe, then [Inno Setup](https://jrsoftware.org/isinfo.php) packages that exe into a proper Setup.exe with a Start Menu entry and uninstaller.

```bash
pip install pyinstaller
python -m PyInstaller --onefile --windowed --name AudioMerger audio_merger.py
```

Then compile `installer/AudioMerger.iss` with Inno Setup's `ISCC.exe` (or open it in the Inno Setup IDE and press Compile). The output lands in `dist_installer/`.

## License

MIT, see [LICENSE](LICENSE).
