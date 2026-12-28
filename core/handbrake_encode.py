"""
HandBrakeCLI encoder — the app's only encode path.

Video encode (single-pass SVT-AV1-Tritium), HDR10+ / Dolby Vision passthrough,
audio and the final mux all run in HandBrakeCLI built against SVT-AV1-Tritium
(Uranite/HandBrake-SVT-AV1-Tritium, installed to bin/handbrake/ by setup). The
queue keeps everything around it: probe, the DoVi skip / quarantine policy,
audio track selection, test-mode segments, SSIMU2 and subtitle sidecars.

Mapping from the job config:
  - preset svt_params → -x key=value:… (Tritium's own option names, parsed by
    the SVT library — the same names SvtAv1EncApp takes as --long-options)
  - autocrop → HandBrake's --crop-mode conservative over AUTOCROP_PREVIEWS
    sampled frames (least crop wins, so a mixed-aspect / IMAX title keeps its
    full frame); the crop it applied is read back from its log
    (parse_applied_crop) for SSIMU2 and the job stats. Off → --crop-mode none
  - resolution_target → --maxWidth / --maxHeight: the picture is downscaled
    (never up) to fit inside the target's box, keeping its shape, the way
    Blu-ray, streaming and HandBrake's own presets define "1080p" — a 2.40:1
    3840x1600 source at 1080p is 1920x800, at 1440p 2560x1066. With
    --non-anamorphic so pixels are always square (SAR 1:1): when a crop doesn't
    scale to exact even sizes, --loose-anamorphic would keep the shape with a
    ~0.1 % pixel-aspect correction instead, and a non-1:1 SAR reads as
    "anamorphic" to some players / Jellyfin client profiles. HandBrake's
    default (auto) anamorphic would keep the width and stretch the pixels
  - nlmeans / nlmeans_tune → --nlmeans=<preset> / --nlmeans-tune: HandBrake's
    NLMeans denoise ahead of the encoder (off by default). Only HandBrake's
    named presets and tunes are passed; anything else means off
  - DoVi P7 → 8.1 conversion, RPU crop correction and HDR10+ passthrough are
    HandBrake's (--hdr-dynamic-metadata); the static HDR10 flags come from its
    own scan of the source
  - chapters and subtitles are stripped (--no-markers, -s none), as is the
    source's container metadata such as its title (--no-metadata); audio
    tracks are left unnamed
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent.parent
HANDBRAKE_DIR = BASE_DIR / "bin" / "handbrake"
HANDBRAKE_CLI = HANDBRAKE_DIR / "HandBrakeCLI.exe"


def handbrake_cli() -> Path:
    """The HandBrakeCLI to run: Settings → Custom HandBrakeCLI (experimental)
    when set, else the setup-installed bin/handbrake/HandBrakeCLI.exe. A custom
    path that has gone missing is returned as is (no silent fallback), so the
    job fails instead of quietly encoding with a different build."""
    from core.app_settings import load_settings

    custom = str(load_settings().get("handbrake_cli_path") or "").strip()
    return Path(custom) if custom else HANDBRAKE_CLI

# "Encoding: task 1 of 1, 12.34 % (45.67 fps, avg 44.00 fps, ETA 00h12m34s)"
# — the fps part only appears once HandBrake has a rate estimate.
PROGRESS_RE = re.compile(
    r"Encoding: task (\d+) of (\d+), ([\d.]+) %"
    r"(?: \(([\d.]+) fps, avg ([\d.]+) fps, ETA (\d+)h(\d+)m(\d+)s\))?"
)

_MIXDOWN = {6: "5point1", 2: "stereo", 1: "mono"}

def _svt_int(params: Dict[str, Any], key: str) -> Optional[int]:
    for k, v in (params or {}).items():
        if str(k).lstrip("-") == key:
            try:
                return int(float(v))
            except (TypeError, ValueError):
                return None
    return None


def drop_crashing_svt_combos(
    svt_params: Dict[str, Any], encoder_preset: Optional[int] = None
) -> Tuple[Dict[str, Any], List[str]]:
    """
    (params safe to pass, notes for the job log). Combinations this
    SVT-AV1-Tritium build can't encode are defused here:

    - enable-daala-rd=1 at SVT preset 6 or faster: HandBrake segfaults
      (deterministic at presets 6 and 10 on the 20261130 build, Tritium
      6ae295f870ed, and still on 20261226 / 257c36297b92; presets 2, 4 and 5
      encode fine). Dropped at those presets.
    """
    params = dict(svt_params or {})
    notes: List[str] = []

    def _drop(key: str) -> None:
        for k in [k for k in params if str(k).lstrip("-") == key]:
            params.pop(k)

    if _svt_int(params, "enable-daala-rd") == 1 and encoder_preset is not None and int(encoder_preset) >= 6:
        _drop("enable-daala-rd")
        notes.append(
            f"enable-daala-rd ignored: at SVT preset {int(encoder_preset)} (6 or faster) it crashes "
            "the encoder (SVT-AV1-Tritium bug) — use preset 5 or slower, or turn it off"
        )
    return params, notes

# Frames HandBrake samples across the title for crop detection (its default
# is 10). Tested with a synthetic title whose full-frame section was 3% of the
# runtime: 10 samples cropped it away, 30 kept the full frame.
AUTOCROP_PREVIEWS = 30

# "+ source: 1920 * 1080, crop (140/140/0/0): 1920 * 800, scale: …" (top/bottom/left/right)
_APPLIED_CROP_RE = re.compile(r"\+ source: \d+ \* \d+, crop \((\d+)/(\d+)/(\d+)/(\d+)\)")
# Logged when the crop/scale filter would be a no-op (nothing cropped or scaled)
_NO_CROP_SCALE = "work: skipping crop/scale filter"


# resolution_target → the box the picture must fit inside; (0, 0) = keep source
RESOLUTION_BOXES: Dict[str, Tuple[int, int]] = {
    "source": (0, 0),
    "1080p": (1920, 1080),
    "1440p": (2560, 1440),
    "2160p": (3840, 2160),
}


def target_box_for(resolution_target: Any) -> Tuple[int, int]:
    """(max width, max height) for a resolution_target label; (0, 0) = no limit."""
    return RESOLUTION_BOXES.get(str(resolution_target or "source").strip().lower(), (0, 0))


def fit_in_box(width: int, height: int, box: Tuple[int, int]) -> Tuple[int, int]:
    """
    Size a width x height picture comes out at inside box: downscale only,
    aspect kept, even dimensions (as HandBrake rounds them). An approximation
    for labels / naming — HandBrake's own result is the reference.
    """
    w, h = int(width or 0), int(height or 0)
    bw, bh = box
    if not (w and h and bw and bh):
        return w, h
    scale = min(bw / w, bh / h, 1.0)
    if scale >= 1.0:
        return w, h
    return int(round(w * scale / 2)) * 2, int(round(h * scale / 2)) * 2


# HandBrake's named NLMeans strengths and content tunes (HandBrakeCLI --help)
NLMEANS_PRESETS = frozenset({"ultralight", "light", "medium", "strong"})
NLMEANS_TUNES = frozenset({"none", "film", "grain", "highmotion", "animation", "tape", "sprite"})


def handbrake_available() -> bool:
    return handbrake_cli().is_file()


def _kbps(bitrate: Any, fallback: int) -> int:
    """'320k' / '320' / 320 → 320."""
    m = re.match(r"\s*(\d+(?:\.\d+)?)\s*k?\s*$", str(bitrate or ""), re.I)
    return int(float(m.group(1))) if m else fallback


def _encopts(svt_params: Dict[str, Any]) -> str:
    parts = []
    for key, val in (svt_params or {}).items():
        if val is None or val == "":
            continue
        parts.append(f"{str(key).lstrip('-')}={val}")
    return ":".join(parts)


def hb_audio_track_numbers(
    all_audio: List[Dict[str, Any]], selected: List[Dict[str, Any]]
) -> List[int]:
    """
    HandBrake numbers audio tracks 1..N in container order — the same order
    ffprobe lists them, so a track's number is its position among the
    source's audio streams (not its absolute ffprobe stream_index).
    """
    order = [t["stream_index"] for t in sorted(all_audio, key=lambda t: t["stream_index"])]
    out = []
    for t in selected:
        try:
            out.append(order.index(t["stream_index"]) + 1)
        except ValueError:
            raise RuntimeError(f"Audio stream {t['stream_index']} not found in source") from None
    return out


def parse_applied_crop(log_text: str) -> Optional[Dict[str, int]]:
    """
    The crop HandBrake actually applied, from its activity log. A cropped job
    logs it on the "+ source:" line of the Crop and Scale filter; an uncropped
    one either has no crop on that line (scale only) or skips the filter
    entirely. The scan's own "autocrop = …" line is NOT used: it's HandBrake's
    majority guess, which conservative mode can override. None when none of
    these lines is found (log format changed), so callers never guess.
    """
    m = _APPLIED_CROP_RE.search(log_text or "")
    if m:
        top, bottom, left, right = (int(v) for v in m.groups())
        return {"left": left, "top": top, "right": right, "bottom": bottom}
    if _NO_CROP_SCALE in (log_text or "") or "+ source:" in (log_text or ""):
        return {"left": 0, "top": 0, "right": 0, "bottom": 0}
    return None


# Lines worth surfacing from a *successful* encode's activity log. HandBrake
# finishes even when the SVT library rejects an option ("error parsing option
# …"), so a typo'd or outdated preset option is otherwise lost silently.
_HB_NOTABLE_RE = re.compile(
    r"error parsing option|Svt\[(?:warn|error|fatal)\]|\bwarning\b|\berror:",
    re.I,
)
_HB_DECODER_RE = re.compile(r"(\S+)-decoder done: (\d+) frames, (\d+) decoder errors")
_HB_FRAMES_RE = re.compile(r"vfr: (\d+) frames output, (\d+) dropped")
_HB_TIMESTAMP_RE = re.compile(r"^\[\d{2}:\d{2}:\d{2}\]\s*")


def app_version() -> str:
    """The checkout's version from its git tags: "v1.0" on a tagged commit,
    "v1.0-3-gabc1234" after it. Empty without git or a repo (ZIP download)."""
    try:
        r = subprocess.run(
            ["git", "describe", "--tags", "--always", "--match", "v*"],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return r.stdout.strip() if r.returncode == 0 else ""


# Read once at startup, so it names the code that is running, not a later pull
APP_VERSION = app_version()

_HB_VERSION_RE = re.compile(r"\bHandBrake (\d\S*)")


def encode_comment(preset_name: Any, crf: Any, svt_preset: Any, hb_log: str) -> str:
    """The output file's comment tag: what made it and with which settings."""
    m = _HB_VERSION_RE.search(hb_log or "")
    return " | ".join([
        f"AV1 Queue {APP_VERSION}".strip(),
        f"preset: {str(preset_name or '').strip() or 'none'}",
        f"CRF {float(crf):g}",
        f"SVT preset {int(svt_preset)}",
        *([f"HandBrake {m.group(1)}"] if m else []),
    ])


def summarize_handbrake_log(log_text: str, max_notes: int = 15) -> Dict[str, Any]:
    """
    {notes, frames, dropped} from a HandBrake activity log. notes are the
    warning / error lines (timestamps stripped, de-duplicated, capped), plus
    one per decoder that reported errors; frames / dropped come from the
    "vfr:" summary (None when absent).
    """
    notes: List[str] = []
    seen = set()
    frames = dropped = None
    for raw in (log_text or "").splitlines():
        line = _HB_TIMESTAMP_RE.sub("", raw).strip()
        if not line:
            continue
        m = _HB_DECODER_RE.search(line)
        if m:
            if int(m.group(3)):
                note = f"{m.group(1)} decoder: {m.group(3)} errors in {m.group(2)} frames"
                if note not in seen:
                    seen.add(note)
                    notes.append(note)
            continue
        m = _HB_FRAMES_RE.search(line)
        if m:
            frames, dropped = int(m.group(1)), int(m.group(2))
            continue
        if _HB_NOTABLE_RE.search(line) and line not in seen:
            seen.add(line)
            notes.append(line)
    if len(notes) > max_notes:
        extra = len(notes) - max_notes
        notes = notes[:max_notes] + [f"… and {extra} more (see the HandBrake log)"]
    return {"notes": notes, "frames": frames, "dropped": dropped}


# libhb's hb_error_code — HandBrakeCLI exits with the work result
_HB_EXIT_REASONS = {
    2: "HandBrake could not open the source (wrong or unreadable input)",
    3: "HandBrake failed to initialise the encode",
    5: "HandBrake could not read the source file",
}
_HB_SYNC_GOT_RE = re.compile(r"sync: got (\d+) frames, (\d+) expected")
_HB_SYNC_FPS_RE = re.compile(r"sync: framerate .*avg ([\d.]+) fps")


def describe_handbrake_failure(returncode: int, log_lines: List[str]) -> str:
    """One-line reason for a failed HandBrakeCLI run, e.g. for exit 5 (read
    error) where it stopped in the source; "" for codes with nothing to add."""
    reason = _HB_EXIT_REASONS.get(returncode)
    if not reason:
        return ""
    text = "\n".join(log_lines)
    m = _HB_SYNC_GOT_RE.search(text)
    if m and int(m.group(2)) > int(m.group(1)):
        got, expected = int(m.group(1)), int(m.group(2))
        where = f"{got * 100 // expected}%"
        fps = _HB_SYNC_FPS_RE.search(text)
        if fps and float(fps.group(1)) > 0:
            secs = int(got / float(fps.group(1)))
            where += f", {secs // 3600}:{secs % 3600 // 60:02d}:{secs % 60:02d} into the video"
        reason += f" — it stopped at {where}"
    if returncode == 5:
        reason += (". Usually a drive that dropped out (USB / network) or a damaged file;"
                   " requeue to retry, and check the drive if it happens again")
    return reason + "."


def build_handbrake_command(
    input_file: Path,
    output_file: Path,
    *,
    container: str,
    crf: float,
    preset: int,
    svt_params: Dict[str, Any],
    audio_tracks: List[Dict[str, Any]],
    audio_track_numbers: List[int],
    autocrop: bool,
    target_box: Tuple[int, int],
    dynamic_metadata: str,
    nlmeans: Any = "off",
    nlmeans_tune: Any = "none",
) -> List[str]:
    """
    audio_tracks come from pipeline.select_and_prioritize_audio (audio_format,
    target_channels, target_bitrate); audio_track_numbers are the
    matching HandBrake track numbers. dynamic_metadata is a
    --hdr-dynamic-metadata value ("all", "hdr10plus", "dolbyvision") or "none".
    """
    webm = str(container).lower() == "webm"
    cmd: List[str] = [
        str(handbrake_cli()),
        "-i", str(input_file),
        "-o", str(output_file),
        "-f", "av_webm" if webm else "av_mp4",
        "--no-markers",
        "-s", "none",
        # Drop the source's container metadata — its title is usually the scene
        # release name, which players can show instead of the library name.
        # HDR / DoVi signalling and track languages are unaffected.
        "--no-metadata",
        "--disable-hw-decoding",
        "-e", "svt_av1_10bit",
        "--encoder-preset", str(int(preset)),
        "-q", f"{float(crf):g}",
    ]
    if not webm:
        cmd.append("-O")  # faststart
    opts = _encopts(svt_params)
    if opts:
        cmd.extend(["-x", opts])

    if autocrop:
        cmd.extend(["--crop-mode", "conservative", "--previews", f"{AUTOCROP_PREVIEWS}:0"])
    else:
        cmd.extend(["--crop-mode", "none"])
    cmd.append("--non-anamorphic")  # square pixels, see the module docstring
    box_w, box_h = target_box or (0, 0)
    if box_w > 0 and box_h > 0:
        # Fit inside the box (downscale only); HandBrake applies both limits
        cmd.extend(["--maxWidth", str(int(box_w)), "--maxHeight", str(int(box_h))])

    strength = str(nlmeans or "off").strip().lower()
    if strength in NLMEANS_PRESETS:
        # Optional-argument option: the value must be joined with "="
        cmd.append(f"--nlmeans={strength}")
        tune = str(nlmeans_tune or "none").strip().lower()
        if tune in NLMEANS_TUNES and tune != "none":
            cmd.extend(["--nlmeans-tune", tune])

    if dynamic_metadata and dynamic_metadata != "none":
        cmd.extend(["--hdr-dynamic-metadata", dynamic_metadata])
    else:
        cmd.append("--no-hdr-dynamic-metadata")

    if audio_tracks:
        encoders, bitrates, mixdowns = [], [], []
        for t in audio_tracks:
            eac3 = str(t.get("audio_format")) == "eac3"
            ch = int(t.get("target_channels") or 2)
            encoders.append("eac3" if eac3 else "opus")
            bitrates.append(str(_kbps(t.get("target_bitrate"), 640 if eac3 else 160)))
            mixdowns.append(_MIXDOWN.get(ch, "stereo"))
        cmd.extend([
            "-a", ",".join(str(n) for n in audio_track_numbers),
            "-E", ",".join(encoders),
            "-B", ",".join(bitrates),
            "-6", ",".join(mixdowns),
            # Unnamed tracks: don't carry the source title (often stale after
            # the re-encode, e.g. "DTS-HD MA 7.1") or invent one — players
            # label them from language, codec and layout
            "--no-keep-aname",
            "--automatic-naming-behaviour", "off",
        ])
    else:
        cmd.extend(["-a", "none"])
    return cmd
