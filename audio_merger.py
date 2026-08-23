#!/usr/bin/env python3
"""Merge sequential ElevenLabs TTS clips into one continuous, boundary-smoothed track.

CLI usage:
    python audio_merger.py <input_dir_or_manifest.txt> -o output.mp3

GUI usage (no arguments):
    python audio_merger.py

All processing is bounded to the first/last N seconds of each clip (default 10s);
the middle of every clip is copied through byte-for-byte. Requires ffmpeg/ffprobe
on PATH (used for decoding/encoding any audio container) and numpy.
"""

import argparse
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import numpy as np

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma"}
AUDIO_FILETYPES = [("Audio files", "*.mp3 *.wav *.m4a *.aac *.flac *.ogg *.wma"), ("All files", "*.*")]

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"

FONT_FAMILY = "Segoe UI"
MONO_FAMILY = "Consolas"

# Shared between the CLI argparse defaults and the GUI, so both stay in sync.
DEFAULTS = dict(
    window_s=10.0, gap_ms=600.0, fade_ms=20.0, gain_ramp_s=1.2, max_gain_db=3.0,
    silence_below_peak_db=40.0, exhale_search_s=2.5, exhale_min_ms=120.0, exhale_max_ms=1800.0,
    exhale_zcr_thresh=0.15, exhale_flatness_thresh=0.12, frame_ms=25.0, hop_ms=10.0,
    bitrate="256k", report=True, dry_run=False, preview_dir=None, preview_s=3.0,
)


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


# --------------------------------------------------------------------------
# File ordering (CLI input resolution)
# --------------------------------------------------------------------------

def resolve_input_list(input_path: Path) -> list[Path]:
    if input_path.is_dir():
        files = [p for p in input_path.iterdir() if p.suffix.lower() in AUDIO_EXTS]
        if not files:
            raise SystemExit(f"No audio files found in {input_path}")
        return sorted(files, key=lambda p: natural_key(p.name))

    if input_path.suffix.lower() == ".txt":
        lines = [
            line.strip()
            for line in input_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        base = input_path.parent
        paths = []
        for line in lines:
            p = Path(line)
            if not p.is_absolute():
                p = base / p
            if not p.exists():
                raise SystemExit(f"Manifest entry not found: {p}")
            paths.append(p)
        if not paths:
            raise SystemExit(f"Manifest {input_path} is empty")
        return paths

    raise SystemExit(f"Input must be a directory of clips or a .txt manifest, got: {input_path}")


# --------------------------------------------------------------------------
# ffmpeg I/O (any container in -> float32 numpy; float32 numpy -> any container out)
# --------------------------------------------------------------------------

def probe_rate_channels(path: Path) -> tuple[int, int]:
    cmd = [
        FFPROBE, "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=sample_rate,channels",
        "-of", "csv=p=0", str(path),
    ]
    out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, text=True)
    parts = out.stdout.strip().split(",")
    sr, ch = int(parts[0]), int(parts[1])
    return sr, ch


def decode_to_array(path: Path, target_sr: int, target_ch: int) -> np.ndarray:
    cmd = [
        FFMPEG, "-v", "error", "-i", str(path),
        "-f", "f32le", "-acodec", "pcm_f32le",
        "-ar", str(target_sr), "-ac", str(target_ch), "-",
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True)
    data = np.frombuffer(proc.stdout, dtype="<f4")
    if target_ch > 1:
        data = data.reshape(-1, target_ch)
    else:
        data = data.reshape(-1, 1)
    return np.ascontiguousarray(data)


def open_encoder(out_path: Path, sr: int, ch: int, bitrate: str) -> subprocess.Popen:
    ext = out_path.suffix.lower()
    cmd = [
        FFMPEG, "-y", "-v", "error",
        "-f", "f32le", "-ar", str(sr), "-ac", str(ch), "-i", "-",
    ]
    if ext == ".mp3":
        cmd += ["-codec:a", "libmp3lame", "-b:a", bitrate]
    elif ext == ".wav":
        cmd += ["-codec:a", "pcm_s16le"]
    elif ext in (".m4a", ".aac"):
        cmd += ["-codec:a", "aac", "-b:a", bitrate]
    elif ext == ".flac":
        cmd += ["-codec:a", "flac"]
    cmd += [str(out_path)]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)


def write_chunk(encoder: subprocess.Popen, samples: np.ndarray) -> None:
    encoder.stdin.write(np.ascontiguousarray(samples, dtype="<f4").tobytes())


# --------------------------------------------------------------------------
# Frame-level DSP primitives
# --------------------------------------------------------------------------

EPS = 1e-10


def frame_starts(n_samples: int, frame_len: int, hop_len: int) -> np.ndarray:
    if n_samples < frame_len:
        return np.array([0])
    last = n_samples - frame_len
    return np.arange(0, last + 1, hop_len)


def frame_rms_db(mono: np.ndarray, starts: np.ndarray, frame_len: int) -> np.ndarray:
    out = np.empty(len(starts))
    for i, s in enumerate(starts):
        frame = mono[s:s + frame_len]
        rms = np.sqrt(np.mean(frame.astype(np.float64) ** 2) + EPS)
        out[i] = 20 * np.log10(rms + EPS)
    return out


def frame_zcr(mono: np.ndarray, starts: np.ndarray, frame_len: int) -> np.ndarray:
    out = np.empty(len(starts))
    for i, s in enumerate(starts):
        frame = mono[s:s + frame_len]
        signs = np.sign(frame)
        signs[signs == 0] = 1
        out[i] = np.mean(signs[:-1] != signs[1:]) if len(signs) > 1 else 0.0
    return out


def frame_spectral_flatness(mono: np.ndarray, starts: np.ndarray, frame_len: int) -> np.ndarray:
    window = np.hanning(frame_len)
    out = np.empty(len(starts))
    for i, s in enumerate(starts):
        frame = mono[s:s + frame_len] * window
        mag = np.abs(np.fft.rfft(frame)) + EPS
        geo_mean = np.exp(np.mean(np.log(mag)))
        arith_mean = np.mean(mag)
        out[i] = geo_mean / arith_mean
    return out


def nearest_zero_crossing(mono: np.ndarray, idx: int, search_samples: int) -> int:
    lo = max(0, idx - search_samples)
    hi = min(len(mono), idx + search_samples)
    window = mono[lo:hi]
    if len(window) < 2:
        return idx
    signs = np.sign(window)
    signs[signs == 0] = 1
    crossings = np.where(signs[:-1] != signs[1:])[0]
    if len(crossings) == 0:
        return idx
    positions = lo + crossings
    return int(positions[np.argmin(np.abs(positions - idx))])


def fade_gain(n: int, fade_in: bool) -> np.ndarray:
    t = np.linspace(0, 1, n)
    if fade_in:
        return 0.5 * (1 - np.cos(np.pi * t))
    return 0.5 * (1 + np.cos(np.pi * t))


# --------------------------------------------------------------------------
# Boundary analysis
# --------------------------------------------------------------------------

class ClipAnalysis:
    def __init__(self):
        self.content_start = 0          # sample idx where leading silence ends (head trim point)
        self.content_end = 0            # sample idx where trailing silence begins (before exhale check)
        self.exhale_start = None        # sample idx where a detected exhale/breath begins, or None
        self.cut_end = 0                # final trailing cut point (exhale_start if found else content_end)
        self.leading_trim_ms = 0.0
        self.trailing_trim_ms = 0.0
        self.exhale_ms = 0.0


def analyze_clip(mono: np.ndarray, sr: int, n_samples: int, is_first: bool,
                  window_s: float, frame_ms: float, hop_ms: float,
                  silence_below_peak_db: float, exhale_search_s: float,
                  exhale_min_ms: float, exhale_max_ms: float,
                  exhale_zcr_thresh: float, exhale_flatness_thresh: float) -> ClipAnalysis:
    frame_len = max(1, int(sr * frame_ms / 1000))
    hop_len = max(1, int(sr * hop_ms / 1000))
    window_samples = int(sr * window_s)

    a = ClipAnalysis()

    # --- Tail: silence trim, then exhale detection, within the last `window_s` seconds ---
    tail_start_sample = max(0, n_samples - window_samples)
    tail = mono[tail_start_sample:]
    starts = frame_starts(len(tail), frame_len, hop_len)
    rms_db = frame_rms_db(tail, starts, frame_len)

    peak_db = np.percentile(rms_db, 95) if len(rms_db) else -90.0
    silence_thresh = peak_db - silence_below_peak_db
    speech_band_hi = peak_db - 12  # frames louder than this are "clearly voiced", not breath

    above = np.where(rms_db > silence_thresh)[0]
    if len(above) == 0:
        content_end_local = 0
    else:
        last_idx = above[-1]
        content_end_local = starts[last_idx] + frame_len
    content_end = tail_start_sample + min(content_end_local, len(tail))
    content_end = min(content_end, n_samples)
    a.content_end = content_end
    a.trailing_trim_ms = (n_samples - content_end) / sr * 1000.0

    # exhale search: walk backward from content_end looking for a contiguous
    # noise-like (high ZCR, high spectral flatness), moderate-loudness run
    exhale_search_samples = int(sr * exhale_search_s)
    ex_region_start = max(tail_start_sample, content_end - exhale_search_samples)
    ex_region = mono[ex_region_start:content_end]
    if len(ex_region) >= frame_len:
        ex_starts = frame_starts(len(ex_region), frame_len, hop_len)
        ex_rms = frame_rms_db(ex_region, ex_starts, frame_len)
        ex_zcr = frame_zcr(ex_region, ex_starts, frame_len)
        ex_flat = frame_spectral_flatness(ex_region, ex_starts, frame_len)

        breathy = (
            (ex_rms > silence_thresh) & (ex_rms < speech_band_hi) &
            (ex_zcr > exhale_zcr_thresh) & (ex_flat > exhale_flatness_thresh)
        )

        # find the run of breathy frames adjacent to the very end of the region
        run_end = len(breathy)
        i = run_end - 1
        while i >= 0 and breathy[i]:
            i -= 1
        run_start = i + 1

        if run_start < run_end:
            dur_ms = (ex_starts[run_end - 1] + frame_len - ex_starts[run_start]) / sr * 1000.0
            if exhale_min_ms <= dur_ms <= exhale_max_ms:
                a.exhale_start = ex_region_start + ex_starts[run_start]
                a.exhale_ms = dur_ms

    a.cut_end = a.exhale_start if a.exhale_start is not None else content_end

    # --- Head: leading silence trim within the first `window_s` seconds (skipped for first clip) ---
    if is_first:
        a.content_start = 0
        a.leading_trim_ms = 0.0
    else:
        head_end_sample = min(n_samples, window_samples)
        head = mono[:head_end_sample]
        h_starts = frame_starts(len(head), frame_len, hop_len)
        h_rms = frame_rms_db(head, h_starts, frame_len)
        h_peak = np.percentile(h_rms, 95) if len(h_rms) else -90.0
        h_thresh = h_peak - silence_below_peak_db
        above_h = np.where(h_rms > h_thresh)[0]
        content_start = h_starts[above_h[0]] if len(above_h) else 0
        a.content_start = int(content_start)
        a.leading_trim_ms = content_start / sr * 1000.0

    return a


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------

def process_and_merge(paths: list[Path], out_path: Path, args, log=print) -> None:
    if not args.dry_run:
        out_path.parent.mkdir(parents=True, exist_ok=True)

    sr, ch = probe_rate_channels(paths[0])
    log(f"Working format: {sr} Hz, {ch} channel(s) (from {paths[0].name})")

    encoder = None if args.dry_run else open_encoder(out_path, sr, ch, args.bitrate)
    gap_samples = int(sr * args.gap_ms / 1000)
    gap_block = np.zeros((gap_samples, ch), dtype=np.float32) if gap_samples > 0 else None
    fade_len = max(1, int(sr * args.fade_ms / 1000))
    zc_search = max(1, int(sr * 0.003))  # +-3ms zero-crossing search window
    gain_ramp_samples = int(sr * args.gain_ramp_s)
    preview_samples = int(sr * args.preview_s)

    if args.preview_dir:
        args.preview_dir.mkdir(parents=True, exist_ok=True)

    prev_tail_rms_db = None
    prev_clip = None
    prev_name = None
    total_samples = 0
    report_lines = []

    for i, path in enumerate(paths):
        is_first = i == 0
        is_last = i == len(paths) - 1
        stereo = decode_to_array(path, sr, ch)
        n = stereo.shape[0]
        mono = stereo.mean(axis=1)

        a = analyze_clip(
            mono, sr, n, is_first,
            window_s=args.window_s, frame_ms=args.frame_ms, hop_ms=args.hop_ms,
            silence_below_peak_db=args.silence_below_peak_db,
            exhale_search_s=args.exhale_search_s,
            exhale_min_ms=args.exhale_min_ms, exhale_max_ms=args.exhale_max_ms,
            exhale_zcr_thresh=args.exhale_zcr_thresh,
            exhale_flatness_thresh=args.exhale_flatness_thresh,
        )

        cut_end = nearest_zero_crossing(mono, a.cut_end, zc_search) if a.cut_end < n else n
        cut_end = max(1, min(cut_end, n))
        content_start = 0 if is_first else nearest_zero_crossing(mono, a.content_start, zc_search)
        content_start = max(0, min(content_start, cut_end - 1))

        clip = stereo[content_start:cut_end].copy()
        clen = clip.shape[0]

        # fade-out at the trailing cut
        fo = min(fade_len, clen)
        if fo > 0:
            g = fade_gain(fo, fade_in=False)
            clip[clen - fo:clen] *= g[:, None]

        # fade-in + loudness nudge at the leading edge (skipped for the very first clip)
        gain_note = ""
        if not is_first:
            fi = min(fade_len, clen)
            if fi > 0:
                g = fade_gain(fi, fade_in=True)
                clip[0:fi] *= g[:, None]

            if prev_tail_rms_db is not None:
                measure_start = min(fade_len, clen)
                measure_len = min(int(sr * 0.8), clen - measure_start)
                if measure_len > 0:
                    head_region = mono[content_start + measure_start:content_start + measure_start + measure_len]
                    head_rms_db = 20 * np.log10(np.sqrt(np.mean(head_region.astype(np.float64) ** 2) + EPS) + EPS)
                    diff_db = float(np.clip(prev_tail_rms_db - head_rms_db, -args.max_gain_db, args.max_gain_db))
                    if abs(diff_db) > 0.2:
                        ramp = min(gain_ramp_samples, clen)
                        taper = np.linspace(1.0, 0.0, ramp)
                        gain_curve = 1.0 + (10 ** (diff_db / 20.0) - 1.0) * taper
                        clip[:ramp] *= gain_curve[:, None]
                        gain_note = f", gain nudge {diff_db:+.1f} dB over {ramp / sr * 1000:.0f}ms"

        # measure this clip's natural trailing loudness (pre fade-out) for the *next* clip's nudge
        measure_len = min(int(sr * 0.8), clen - fo)
        if measure_len > 0:
            tail_region = mono[content_start:cut_end]
            tail_region = tail_region[max(0, len(tail_region) - fo - measure_len):len(tail_region) - fo] if fo > 0 else tail_region[-measure_len:]
            if len(tail_region) > 0:
                prev_tail_rms_db = 20 * np.log10(np.sqrt(np.mean(tail_region.astype(np.float64) ** 2) + EPS) + EPS)

        if args.preview_dir and not is_first and prev_clip is not None:
            tail_part = prev_clip[-min(preview_samples, prev_clip.shape[0]):]
            head_part = clip[:min(preview_samples, clen)]
            pieces = [tail_part]
            if gap_block is not None:
                pieces.append(gap_block)
            pieces.append(head_part)
            preview_audio = np.concatenate(pieces, axis=0)
            preview_path = args.preview_dir / f"boundary_{i:02d}_{prev_name}__{path.stem}{out_path.suffix}"
            penc = open_encoder(preview_path, sr, ch, args.bitrate)
            write_chunk(penc, preview_audio)
            penc.stdin.close()
            penc.stderr.read()
            penc.wait()

        if not args.dry_run:
            write_chunk(encoder, clip)
        total_samples += clen

        if not is_last and gap_block is not None:
            if not args.dry_run:
                write_chunk(encoder, gap_block)
            total_samples += gap_samples

        prev_clip = clip
        prev_name = path.stem

        exhale_note = f", exhale trimmed ({a.exhale_ms:.0f}ms)" if a.exhale_start is not None else ""
        lead_note = "" if is_first else f", lead-in trimmed {a.leading_trim_ms:.0f}ms"
        line = (f"[{i+1}/{len(paths)}] {path.name}: "
                f"tail trimmed {a.trailing_trim_ms:.0f}ms{exhale_note}{lead_note}{gain_note}")
        log(line)
        report_lines.append(line)

    duration_s = total_samples / sr

    if args.dry_run:
        log(f"\n[dry-run] {len(paths)} clips analyzed, nothing written ({duration_s/60:.1f} min would result)")
    else:
        encoder.stdin.close()
        err = encoder.stderr.read().decode(errors="ignore")
        ret = encoder.wait()
        if ret != 0:
            raise RuntimeError(f"ffmpeg encode failed:\n{err}")
        log(f"\nDone. {len(paths)} clips merged -> {out_path} ({duration_s/60:.1f} min)")

    if args.report:
        report_path = out_path.with_suffix(out_path.suffix + ".report.txt")
        report_path.write_text("\n".join(report_lines) + f"\n\nTotal duration: {duration_s/60:.1f} min\n", encoding="utf-8")
        log(f"Report written to {report_path}")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def run_cli():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("input", type=Path, help="Directory of ordered clips, or a .txt manifest (one file per line)")
    p.add_argument("-o", "--output", type=Path, required=True, help="Output file (extension controls format)")

    p.add_argument("--window-s", type=float, default=DEFAULTS["window_s"], help="Seconds at start/end of each clip eligible for processing (default 10)")
    p.add_argument("--gap-ms", type=float, default=DEFAULTS["gap_ms"], help="Silence inserted between clips, ms (default 600)")
    p.add_argument("--fade-ms", type=float, default=DEFAULTS["fade_ms"], help="Fade-in/out length at each cut, ms (default 20)")
    p.add_argument("--gain-ramp-s", type=float, default=DEFAULTS["gain_ramp_s"], help="How long the loudness-matching nudge tapers off, seconds (default 1.2)")
    p.add_argument("--max-gain-db", type=float, default=DEFAULTS["max_gain_db"], help="Cap on the start-of-clip loudness nudge, dB (default 3)")

    p.add_argument("--silence-below-peak-db", type=float, default=DEFAULTS["silence_below_peak_db"], help="dB below a clip's own peak considered silence (default 40)")

    p.add_argument("--exhale-search-s", type=float, default=DEFAULTS["exhale_search_s"], help="How far back from the trailing silence point to look for a breath sound (default 2.5)")
    p.add_argument("--exhale-min-ms", type=float, default=DEFAULTS["exhale_min_ms"], help="Minimum plausible breath duration, ms (default 120)")
    p.add_argument("--exhale-max-ms", type=float, default=DEFAULTS["exhale_max_ms"], help="Maximum plausible breath duration, ms (default 1800)")
    p.add_argument("--exhale-zcr-thresh", type=float, default=DEFAULTS["exhale_zcr_thresh"], help="Zero-crossing-rate threshold for breath/noise detection (default 0.15)")
    p.add_argument("--exhale-flatness-thresh", type=float, default=DEFAULTS["exhale_flatness_thresh"], help="Spectral flatness threshold for breath/noise detection, 0-1 (default 0.12; lossy mp3 encoding compresses noise flatness a lot, so this is intentionally low -- zero-crossing-rate is the primary gate)")

    p.add_argument("--frame-ms", type=float, default=DEFAULTS["frame_ms"], help="Analysis frame length, ms (default 25)")
    p.add_argument("--hop-ms", type=float, default=DEFAULTS["hop_ms"], help="Analysis frame hop, ms (default 10)")

    p.add_argument("--bitrate", type=str, default=DEFAULTS["bitrate"], help="Bitrate for lossy output formats (default 256k)")
    p.add_argument("--no-report", dest="report", action="store_false", help="Skip writing the .report.txt sidecar")
    p.add_argument("--dry-run", action="store_true", help="Analyze and print the report only -- skip writing the merged audio (fast threshold tuning)")
    p.add_argument("--preview-dir", type=Path, default=None, help="Write a short clip around each boundary here (tail of clip A + gap + head of clip B) so you can spot-check joins without listening to the whole file")
    p.add_argument("--preview-s", type=float, default=DEFAULTS["preview_s"], help="Seconds of audio on each side of a boundary to include in preview clips (default 3)")

    args = p.parse_args()

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        raise SystemExit("ffmpeg/ffprobe not found on PATH.")

    paths = resolve_input_list(args.input)
    print(f"{len(paths)} clip(s), in order:")
    for path in paths:
        print(f"  {path.name}")
    print()

    try:
        process_and_merge(paths, args.output, args)
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None


# --------------------------------------------------------------------------
# GUI
# --------------------------------------------------------------------------

class MergerApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title("Audio Merger")
        root.geometry("820x780")
        root.minsize(780, 620)

        self._setup_style()

        self.clips: list[Path] = []
        self.log_queue: queue.Queue = queue.Queue()

        self.output_dir_var = tk.StringVar()
        self.output_name_var = tk.StringVar(value="merged")
        self.output_preview_var = tk.StringVar()
        self.output_dir_var.trace_add("write", self._update_output_preview)
        self.output_name_var.trace_add("write", self._update_output_preview)

        self._build_ui()
        self._update_output_preview()
        self._poll_log_queue()

    # ---------------------------------------------------------------- style

    def _setup_style(self):
        self.root.option_add("*Font", (FONT_FAMILY, 10))
        style = ttk.Style(self.root)
        for theme in ("vista", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break
        style.configure("Hint.TLabel", font=(FONT_FAMILY, 8), foreground="#777777")
        style.configure("Subheading.TLabel", font=(FONT_FAMILY, 9), foreground="#666666")
        style.configure("Preview.TLabel", font=(FONT_FAMILY, 9), foreground="#444444")
        style.configure("TButton", padding=6)
        style.configure("Accent.TButton", padding=6)
        self.root.configure(background=style.lookup("TFrame", "background"))

    # ------------------------------------------------------------------ UI

    def _build_ui(self):
        body = ttk.Frame(self.root, padding=(18, 18, 18, 18))
        body.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        # the clip list and the log are the two areas allowed to shrink/grow with the
        # window; everything else keeps its natural size so it never gets pushed off
        body.rowconfigure(1, weight=2)
        body.rowconfigure(6, weight=1)

        # --- clip list -------------------------------------------------
        ttk.Label(body, text="Clips, in the order they'll be merged").grid(row=0, column=0, sticky="w")

        list_frame = ttk.Frame(body)
        list_frame.grid(row=1, column=0, sticky="nsew", pady=(6, 0))

        self.listbox = tk.Listbox(
            list_frame, height=6, selectmode="extended", activestyle="none",
            font=(FONT_FAMILY, 10), borderwidth=1, relief="solid", highlightthickness=0,
        )
        self.listbox.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=self.listbox.yview)
        scrollbar.pack(side="right", fill="y")
        self.listbox.config(yscrollcommand=scrollbar.set)

        btns = ttk.Frame(body)
        btns.grid(row=2, column=0, sticky="ew", pady=(10, 18))
        ttk.Button(btns, text="Add Files...", command=self.add_files).pack(side="left")
        ttk.Button(btns, text="Add Folder...", command=self.add_folder).pack(side="left", padx=(6, 0))
        ttk.Frame(btns, width=16).pack(side="left")  # spacer
        ttk.Button(btns, text="↑ Move Up", command=self.move_up).pack(side="left")
        ttk.Button(btns, text="↓ Move Down", command=self.move_down).pack(side="left", padx=(6, 0))
        ttk.Frame(btns, width=16).pack(side="left")  # spacer
        ttk.Button(btns, text="Remove", command=self.remove_selected).pack(side="left")
        ttk.Button(btns, text="Clear All", command=self.clear_all).pack(side="left", padx=(6, 0))

        # --- output ------------------------------------------------------
        out_group = ttk.LabelFrame(body, text="Output", padding=14)
        out_group.grid(row=3, column=0, sticky="ew", pady=(0, 16))
        out_group.columnconfigure(1, weight=1)

        ttk.Label(out_group, text="Save to folder:").grid(row=0, column=0, sticky="w")
        ttk.Entry(out_group, textvariable=self.output_dir_var).grid(row=0, column=1, sticky="ew", padx=8)
        ttk.Button(out_group, text="Browse...", command=self.browse_output_folder).grid(row=0, column=2)
        ttk.Label(
            out_group, text="Leave blank to save next to your clips.", style="Hint.TLabel",
        ).grid(row=1, column=1, sticky="w", padx=8, pady=(3, 12))

        ttk.Label(out_group, text="File name:").grid(row=2, column=0, sticky="w")
        name_row = ttk.Frame(out_group)
        name_row.grid(row=2, column=1, sticky="w", padx=8)
        ttk.Entry(name_row, textvariable=self.output_name_var, width=24).pack(side="left")
        self.ext_label = ttk.Label(name_row, text=".mp3", style="Subheading.TLabel")
        self.ext_label.pack(side="left", padx=(3, 0))
        ttk.Label(
            out_group, text="No extension needed — it's matched to your clips' format automatically.",
            style="Hint.TLabel",
        ).grid(row=3, column=1, sticky="w", padx=8, pady=(3, 12))

        ttk.Label(out_group, text="Will save as:").grid(row=4, column=0, sticky="w")
        ttk.Label(out_group, textvariable=self.output_preview_var, style="Preview.TLabel").grid(
            row=4, column=1, columnspan=2, sticky="w", padx=8,
        )

        # --- options -------------------------------------------------
        opts_group = ttk.LabelFrame(body, text="Options", padding=14)
        opts_group.grid(row=4, column=0, sticky="ew", pady=(0, 16))

        self.gap_var = tk.StringVar(value=str(int(DEFAULTS["gap_ms"])))
        self.fade_var = tk.StringVar(value=str(int(DEFAULTS["fade_ms"])))
        self.bitrate_var = tk.StringVar(value=DEFAULTS["bitrate"])

        opts_group.columnconfigure((0, 1, 2), weight=1, uniform="opt")

        self._add_option(
            opts_group, col=0, label="Gap between clips (ms)", var=self.gap_var, width=8,
            hint="Tiny silence added between clips so the next one doesn't start mid-breath. 1000 = 1 sec.",
        )
        self._add_option(
            opts_group, col=1, label="Fade length (ms)", var=self.fade_var, width=8,
            hint="How gently each cut eases in/out, so joins don't click or feel abrupt.",
        )
        self._add_option(
            opts_group, col=2, label="Bitrate (compressed formats)", var=self.bitrate_var, width=8,
            hint="Audio quality for MP3/AAC output. Higher = better quality, bigger file.",
        )

        # --- actions -------------------------------------------------
        action_frame = ttk.Frame(body)
        action_frame.grid(row=5, column=0, sticky="ew", pady=(0, 14))
        self.preview_btn = ttk.Button(action_frame, text="Preview Boundaries...", command=self.run_preview)
        self.preview_btn.pack(side="left")
        self.merge_btn = ttk.Button(action_frame, text="Merge", style="Accent.TButton", command=self.run_merge)
        self.merge_btn.pack(side="left", padx=6)
        self.open_output_btn = ttk.Button(action_frame, text="Open Output Folder", command=self.open_output_folder, state="disabled")
        self.open_output_btn.pack(side="left")

        # --- log -------------------------------------------------------
        log_frame = ttk.LabelFrame(body, text="Log", padding=8)
        log_frame.grid(row=6, column=0, sticky="nsew")

        self.log_text = tk.Text(
            log_frame, height=6, state="disabled", wrap="word",
            font=(MONO_FAMILY, 9), borderwidth=0, background="#fafafa",
        )
        self.log_text.pack(side="left", fill="both", expand=True)
        log_scrollbar = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        log_scrollbar.pack(side="right", fill="y")
        self.log_text.config(yscrollcommand=log_scrollbar.set)

    def _add_option(self, parent, col, label, var, width, hint):
        frame = ttk.Frame(parent)
        frame.grid(row=0, column=col, sticky="new", padx=(0 if col == 0 else 20, 0))
        ttk.Label(frame, text=label, wraplength=190, justify="left").pack(anchor="w")
        ttk.Entry(frame, textvariable=var, width=width).pack(anchor="w", pady=(3, 3))
        ttk.Label(frame, text=hint, style="Hint.TLabel", justify="left", wraplength=190).pack(anchor="w")

    # ------------------------------------------------------------ clip list

    def add_files(self):
        paths = filedialog.askopenfilenames(title="Select clips", filetypes=AUDIO_FILETYPES)
        for p in paths:
            self.clips.append(Path(p))
            self.listbox.insert("end", Path(p).name)
        self._maybe_default_output_dir()
        self._update_output_preview()

    def add_folder(self):
        folder = filedialog.askdirectory(title="Select folder of clips")
        if not folder:
            return
        files = sorted(
            [p for p in Path(folder).iterdir() if p.suffix.lower() in AUDIO_EXTS],
            key=lambda p: natural_key(p.name),
        )
        if not files:
            messagebox.showwarning("No audio files", f"No audio files found in {folder}")
            return
        self.clips = files
        self.listbox.delete(0, "end")
        for p in files:
            self.listbox.insert("end", p.name)
        self._maybe_default_output_dir()
        self._update_output_preview()

    def move_up(self):
        for i in sorted(self.listbox.curselection()):
            if i == 0:
                continue
            self._swap(i - 1, i)
            self.listbox.selection_set(i - 1)

    def move_down(self):
        for i in sorted(self.listbox.curselection(), reverse=True):
            if i >= len(self.clips) - 1:
                continue
            self._swap(i, i + 1)
            self.listbox.selection_set(i + 1)

    def _swap(self, i, j):
        self.clips[i], self.clips[j] = self.clips[j], self.clips[i]
        ti, tj = self.listbox.get(i), self.listbox.get(j)
        self.listbox.delete(i, j)
        self.listbox.insert(i, tj)
        self.listbox.insert(j, ti)

    def remove_selected(self):
        for i in sorted(self.listbox.curselection(), reverse=True):
            del self.clips[i]
            self.listbox.delete(i)
        self._update_output_preview()

    def clear_all(self):
        self.clips = []
        self.listbox.delete(0, "end")
        self._update_output_preview()

    def _maybe_default_output_dir(self):
        if not self.output_dir_var.get() and self.clips:
            self.output_dir_var.set(str(self.clips[0].parent))

    # ------------------------------------------------------------- output

    def _current_ext(self) -> str:
        return self.clips[0].suffix if self.clips else ".mp3"

    def _clean_name(self) -> str:
        name = self.output_name_var.get().strip() or "merged"
        if Path(name).suffix.lower() in AUDIO_EXTS:
            name = Path(name).stem
        return name

    def _update_output_preview(self, *args):
        ext = self._current_ext()
        self.ext_label.config(text=ext)
        folder = self.output_dir_var.get().strip() or (str(self.clips[0].parent) if self.clips else "")
        name = self._clean_name()
        if folder:
            self.output_preview_var.set(str(Path(folder) / f"{name}{ext}"))
        else:
            self.output_preview_var.set(f"{name}{ext}   (add clips or choose a folder)")

    def browse_output_folder(self):
        folder = filedialog.askdirectory(title="Choose an output folder")
        if folder:
            self.output_dir_var.set(folder)

    def _resolve_output_path(self) -> Path | None:
        folder = self.output_dir_var.get().strip() or (str(self.clips[0].parent) if self.clips else "")
        if not folder:
            return None
        return Path(folder) / f"{self._clean_name()}{self._current_ext()}"

    # --------------------------------------------------------- running it

    def _common_checks(self) -> bool:
        if len(self.clips) < 2:
            messagebox.showerror("Not enough clips", "Add at least two clips to merge.")
            return False
        try:
            float(self.gap_var.get())
            float(self.fade_var.get())
        except ValueError:
            messagebox.showerror("Invalid options", "Gap and fade must be numbers.")
            return False
        return True

    def run_merge(self):
        if not self._common_checks():
            return
        out_path = self._resolve_output_path()
        if out_path is None:
            messagebox.showerror("No output folder", "Add clips or choose an output folder first.")
            return
        self._last_output_path = out_path
        args = self._build_args(out_path=out_path, dry_run=False, preview_dir=None)
        self._run(args, on_done=self._on_merge_done)

    def run_preview(self):
        if not self._common_checks():
            return
        preview_dir = filedialog.askdirectory(title="Where should boundary previews go?")
        if not preview_dir:
            return
        placeholder_out = Path(preview_dir) / "_dryrun.mp3"
        args = self._build_args(out_path=placeholder_out, dry_run=True, preview_dir=Path(preview_dir))
        self._run(args, on_done=lambda: self._on_preview_done(preview_dir))

    def _build_args(self, out_path: Path, dry_run: bool, preview_dir: Path | None):
        overrides = dict(
            gap_ms=float(self.gap_var.get()),
            fade_ms=float(self.fade_var.get()),
            bitrate=self.bitrate_var.get(),
            dry_run=dry_run,
            preview_dir=preview_dir,
        )
        namespace = argparse.Namespace(**{**DEFAULTS, **overrides})
        namespace.out_path = out_path
        return namespace

    def _run(self, args, on_done):
        clips = list(self.clips)
        out_path = args.out_path
        self._set_running(True)
        self._clear_log()
        self._append_log("Working...\n\n")

        def log(text):
            self.log_queue.put(text + "\n")

        def worker():
            ok = True
            try:
                process_and_merge(clips, out_path, args, log=log)
            except Exception as exc:
                ok = False
                log(f"\nFailed: {exc}")
            self.log_queue.put(("__DONE__", ok, on_done))

        threading.Thread(target=worker, daemon=True).start()

    def _poll_log_queue(self):
        try:
            while True:
                item = self.log_queue.get_nowait()
                if isinstance(item, tuple) and item[0] == "__DONE__":
                    _, ok, on_done = item
                    self._set_running(False)
                    if ok:
                        on_done()
                    else:
                        messagebox.showerror("Failed", "See the log for details.")
                else:
                    self._append_log(item)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_log_queue)

    def _on_merge_done(self):
        self.open_output_btn.config(state="normal")
        messagebox.showinfo("Done", f"Merged file written to:\n{self._last_output_path}")

    def _on_preview_done(self, preview_dir):
        if messagebox.askyesno("Previews ready", f"Boundary previews written to:\n{preview_dir}\n\nOpen that folder now?"):
            os.startfile(preview_dir)

    def open_output_folder(self):
        out = getattr(self, "_last_output_path", None)
        if out and out.exists():
            os.startfile(out.parent)

    def _set_running(self, running: bool):
        state = "disabled" if running else "normal"
        self.preview_btn.config(state=state)
        self.merge_btn.config(state=state)

    def _clear_log(self):
        self.log_text.config(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.config(state="disabled")

    def _append_log(self, text):
        self.log_text.config(state="normal")
        self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text.config(state="disabled")


def run_gui():
    root = tk.Tk()
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        root.withdraw()
        messagebox.showerror(
            "Missing ffmpeg",
            "ffmpeg/ffprobe not found on PATH. Install ffmpeg, make sure it's on PATH, then relaunch.",
        )
        return
    MergerApp(root)
    root.mainloop()


# --------------------------------------------------------------------------

def main():
    if len(sys.argv) > 1:
        run_cli()
    else:
        run_gui()


if __name__ == "__main__":
    main()
