import json
import math
import os
import queue
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from fractions import Fraction
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory, abort, Response

# Overridable by environment so the module can be imported and tested outside
# the container (the defaults are the paths inside the Docker image).
FFMPEG = os.environ.get("MEDIAFORGE_FFMPEG", "/usr/lib/jellyfin-ffmpeg/ffmpeg")
FFPROBE = os.environ.get("MEDIAFORGE_FFPROBE", "/usr/lib/jellyfin-ffmpeg/ffprobe")

LIBRARY_DIR = Path(os.environ.get("MEDIAFORGE_LIBRARY", "/library"))
UPLOAD_DIR = Path(os.environ.get("MEDIAFORGE_UPLOADS", "/data/uploads"))
OUTPUT_DIR = Path(os.environ.get("MEDIAFORGE_OUTPUT", "/data/output"))
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".ts", ".wmv", ".flv"}

# Tag statistici che mkvmerge scrive per traccia (BPS, DURATION,
# NUMBER_OF_FRAMES, NUMBER_OF_BYTES, entrambi anche in versione "-eng"):
# "-map_metadata 0" li copia alla cieca dal sorgente anche quando lo stream
# viene ricodificato a un peso/bitrate completamente diverso, ingannando
# MediaInfo/mkvmerge stessi (che senza un BPS esplicito calcolano il bitrate
# da NUMBER_OF_BYTES/DURATION, tornando comunque al valore stantio del
# sorgente) - vanno quindi svuotati esplicitamente sugli stream ricodificati.
# Stesso fix della versione desktop (github.com/milanone/MediaForge).
STATS_TAGS_MKV = ("BPS", "BPS-eng", "DURATION", "DURATION-eng",
                   "NUMBER_OF_FRAMES", "NUMBER_OF_FRAMES-eng",
                   "NUMBER_OF_BYTES", "NUMBER_OF_BYTES-eng")

app = Flask(__name__, static_folder="static", static_url_path="")

jobs = {}


# ---------------------------------------------------------------------------
# Encoder detection: a 1-frame real encode, not just "ffmpeg -encoders"
# (hevc_qsv/h264_qsv show up there even without the matching GPU present).
# ---------------------------------------------------------------------------
def encoder_works(encoder: str) -> bool:
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "lavfi", "-i", "color=c=black:s=256x144:d=0.1",
           "-frames:v", "1", "-c:v", encoder, "-f", "null", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=25, stdin=subprocess.DEVNULL)
        return r.returncode == 0
    except Exception:
        return False


CANDIDATE_ENCODERS = [
    ("hevc_qsv", "HEVC (QSV - hardware)"),
    ("h264_qsv", "H.264 (QSV - hardware)"),
    ("libx265", "HEVC (CPU - software)"),
]
AVAILABLE_ENCODERS = [
    {"value": v, "label": l} for v, l in CANDIDATE_ENCODERS
    if v == "libx265" or encoder_works(v)
]
COPY_VIDEO = "copy"   # codec value of "Copia originale": -c:v copy, every video option is off
AVAILABLE_ENCODERS.append({"value": COPY_VIDEO, "label": "Copia originale (nessuna ricodifica)"})


def resolve_bin_path(rel_path: str, source_type: str) -> Path:
    base = UPLOAD_DIR if source_type == "upload" else LIBRARY_DIR
    p = (base / rel_path).resolve()
    if not str(p).startswith(str(base.resolve())):
        abort(403)
    return p


def ffprobe_json(path: Path):
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "-show_chapters", str(path)],
        capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
    )
    return json.loads(r.stdout or "{}")


def real_video_bitrate(path: Path, duration):
    """Bitrate reale del flusso video: somma i byte dei singoli pacchetti
    (non una stima dal bitrate del contenitore, spesso assente/impreciso su mkv)."""
    if not duration or duration <= 0:
        return None
    try:
        r = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "v:0",
             "-show_entries", "packet=size", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
        )
        total = sum(int(l) for l in r.stdout.splitlines() if l.strip().isdigit())
        return round(total * 8 / duration) if total > 0 else None
    except Exception:
        return None


def read_video_packets(path: Path, timeout: int = 600) -> list:
    """(time s, size bytes) of every packet of the first video stream, sorted by time (same as the desktop app's
    read_video_packets): container-level demuxing, no decoding. The time is the pts, or the dts if there is no pts."""
    r = subprocess.run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,dts_time,size",
         "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    out = []
    for line in r.stdout.splitlines():
        parts = line.split(",")
        if len(parts) < 3:
            continue
        t = parts[0] if parts[0] not in ("", "N/A") else parts[1]
        try:
            out.append((float(t), int(parts[2])))
        except ValueError:
            continue
    out.sort()
    return out


def bucket_bitrates(packets: list, step: float, duration: float = None) -> list:
    """Exact video bitrate over the film time: [(start s, kbps)] for consecutive intervals of `step` seconds (same
    as the desktop app's bucket_bitrates). The last interval is divided by its real length, and skipped if < 1 s."""
    if not packets or step <= 0:
        return []
    t0 = packets[0][0]
    total = max(duration or 0.0, packets[-1][0] - t0)
    n = max(1, math.ceil(total / step - 1e-9))
    sums = [0] * n
    for t, size in packets:
        sums[min(n - 1, int((t - t0) // step))] += size
    out = []
    for i, s in enumerate(sums):
        length = min(step, total - i * step)
        if length >= 1.0:
            out.append((i * step, s * 8 / length / 1000))
    return out


def bitrate_chart_rows(job, step, with_source=False):
    """Rows [(start, end, kbps, source_kbps|None)] of a finished job; the packets are cached in the job."""
    dst = Path(job["dst"])
    if not dst.exists():
        raise FileNotFoundError("file di output non trovato")
    if "_packets" not in job:
        job["_packets"] = read_video_packets(dst)
    packets = job["_packets"]
    duration = job.get("duration")
    pts = bucket_bitrates(packets, step, duration)
    src_pts = {}
    if with_source:
        if "_src_packets" not in job:
            job["_src_packets"] = read_video_packets(Path(job["src"]), timeout=1800)
        src_pts = dict(bucket_bitrates(job["_src_packets"], step, duration))
    total = max(duration or 0.0, packets[-1][0] - packets[0][0]) if packets else 0.0
    return [(s, min(s + step, total), k, src_pts.get(s)) for s, k in pts]


def display_path(p):
    """Path as the page shows it: relative to the library ("/torrent-downloads/...") or to the output folder
    ("/output/..."); just the file name for anything else."""
    p = Path(p).resolve()
    for base, label in ((LIBRARY_DIR, ()), (OUTPUT_DIR, ("output",))):
        try:
            return "/" + "/".join(label + p.relative_to(base.resolve()).parts)
        except ValueError:
            continue
    return p.name


# Packets of the files whose chart was asked for from the page (not from a job): a few entries, oldest dropped, and
# a file that changed (size or time) is read again
_file_jobs = {}


def file_bitrate_job(path):
    st = path.stat()
    key = (str(path), st.st_mtime_ns, st.st_size)
    job = _file_jobs.get(key)
    if job is None:
        if len(_file_jobs) >= 3:
            _file_jobs.pop(next(iter(_file_jobs)))
        duration = float(ffprobe_json(path).get("format", {}).get("duration") or 0) or None
        job = _file_jobs[key] = {"dst": str(path), "duration": duration}
    return job


def bitrate_csv_text(rows, with_source=False):
    """Comma-separated: `time_s,kbps[,source_kbps]`. One time column, the middle of each interval (where the chart
    draws the point), in seconds."""
    head = "time_s,kbps" + (",source_kbps" if with_source else "")
    lines = [head]
    for s, e, k, sk in rows:
        line = f"{(s + e) / 2:.1f},{k:.1f}"
        if with_source:
            line += "," + ("" if sk is None else f"{sk:.1f}")
        lines.append(line)
    return "\n".join(lines) + "\n"


def save_bitrate_csv(job):
    """Writes <output>_bitrate.csv (1-minute steps) next to the finished file; failures are silent (it is a bonus)."""
    try:
        rows = bitrate_chart_rows(job, 60)
        if rows:
            dst = Path(job["dst"])
            csv_path = dst.with_name(dst.stem + "_bitrate.csv")
            csv_path.write_text(bitrate_csv_text(rows), encoding="utf-8")
            job["bitrate_csv"] = True
            job["bitrate_csv_path"] = display_path(csv_path)
    except Exception:
        pass


def declared_video_bitrate(video):
    """Bitrate video GIA dichiarato nel file (senza ricalcolarlo): campo bit_rate
    genuino di ffprobe, o in mancanza i tag BPS/BPS-eng (comuni su file mkv gia
    passati da mkvpropedit/ffmpeg -map_metadata). None se non c'e nulla di dichiarato."""
    if not video:
        return None
    br = video.get("bit_rate")
    if br:
        try:
            return int(br)
        except (TypeError, ValueError):
            pass
    tags = video.get("tags", {}) or {}
    for key in ("BPS", "BPS-eng"):
        if tags.get(key):
            try:
                return int(tags[key])
            except (TypeError, ValueError):
                pass
    return None


def audio_output_kbps(opts, probe):
    """kbps of the audio tracks that end up in the output file: the declared bitrate of each copied track, the
    chosen bitrate of each re-encoded one. ffmpeg's progress line (size=, bitrate=) counts the WHOLE output file,
    so run_encode subtracts this to show the video bitrate in the live chart. Audio is usually constant bitrate
    (AC-3, E-AC-3, AAC), so a constant is a good estimate; it is not for lossless or VBR audio (TrueHD, FLAC, DTS-HD).
    None when it cannot be known (audio-only job, or a copied track with no declared bitrate): nothing is then
    subtracted and the page says the chart includes the audio."""
    if opts.get("audio_only") or opts.get("mode") in ("fix_hvc1", "fix_bitrate"):
        return None
    _, audio, _, _ = simplify_streams(probe)
    idx = opts.get("audio_indices")
    chosen = audio if idx is None else [audio[i] for i in idx if 0 <= i < len(audio)]
    mode = opts.get("audio_mode", "copy")
    if film_speed(opts) != 1.0 and mode not in AUDIO_DEFAULT_BITRATE:     # re-encoded like the source
        rates = [speed_audio_codec(s)[1] for s in chosen]
        return None if None in rates else float(sum(rates))
    total = 0.0
    for s in chosen:
        if mode in AUDIO_DEFAULT_BITRATE:           # re-encoded at a fixed bitrate
            try:
                total += int(opts.get("audio_bitrate") or AUDIO_DEFAULT_BITRATE[mode])
            except (TypeError, ValueError):
                total += AUDIO_DEFAULT_BITRATE[mode]
        else:                                        # copied
            br = declared_video_bitrate(s)           # generic: bit_rate field or BPS tag of any stream
            if br is None:
                return None
            total += br / 1000
    return total


def simplify_streams(probe):
    streams = probe.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    duration = float(probe.get("format", {}).get("duration") or 0) or None
    return video, audio, subs, duration


# ---------------------------------------------------------------------------
# ffmpeg command construction
# ---------------------------------------------------------------------------
PRESETS = ["veryfast", "faster", "fast", "medium", "slow", "slower", "veryslow"]

# Stesse 4 scelte audio di MediaForge desktop, stessi bitrate DI DEFAULT
# (l'utente puo comunque cambiarli, vedi opts["audio_bitrate"])
AUDIO_ONLY_EXT = {"copy": ".mka", "aac": ".aac", "ac3": ".ac3", "mp3": ".mp3"}
AUDIO_DEFAULT_BITRATE = {"aac": 128, "ac3": 384, "mp3": 128}


def audio_codec_args(mode: str, bitrate=None) -> list:
    if mode == "copy":
        return ["-c:a", "copy"]
    if mode not in AUDIO_DEFAULT_BITRATE:
        return ["-c:a", "copy"]
    try:
        br = int(bitrate) if bitrate else AUDIO_DEFAULT_BITRATE[mode]
    except (TypeError, ValueError):
        br = AUDIO_DEFAULT_BITRATE[mode]
    if mode == "aac":
        return ["-c:a", "aac", "-b:a", f"{br}k"]
    if mode == "ac3":
        return ["-c:a", "ac3", "-b:a", f"{br}k"]
    if mode == "mp3":
        return ["-c:a", "mp3", "-b:a", f"{br}k", "-ar", "44100"]


def parse_ratio(ratio_str):
    """Accetta '16:9', '1.85:1' o un decimale puro '1.85' (come in MediaForge)."""
    if not ratio_str:
        return None
    s = ratio_str.strip()
    try:
        if ":" in s or "/" in s:
            num, den = s.replace(":", "/").split("/")
            return float(num) / float(den)
        return float(s)
    except (ValueError, ZeroDivisionError):
        return None


def sar_numeric(video):
    """Sample aspect ratio as a number. 1.0 when absent, unknown ("0:1" and "N/A" are what ffprobe
    prints for an unknown SAR, not "non-square") or invalid. Same rules as the desktop sar_numerico."""
    sar = ((video or {}).get("sample_aspect_ratio") or "").strip()
    if not sar or sar in ("0:1", "N/A"):
        return 1.0
    try:
        if ":" in sar:
            n, d = sar.split(":")
            n, d = float(n), float(d)
            return n / d if d else 1.0
        val = float(sar)
        return val if val > 0 else 1.0
    except ValueError:
        return 1.0


def original_ratio(video):
    """Current display ratio of the file (the "Originale" choice): the DAR written in the file when it is valid,
    else width * sar / height. None when it cannot be determined. Same as the desktop rapporto_originale."""
    if not video:
        return None
    dar = (video.get("display_aspect_ratio") or "").strip()
    if dar and dar not in ("0:1", "N/A"):
        val = parse_ratio(dar)
        if val:
            return val
    w, h = video.get("width"), video.get("height")
    if not w or not h:
        return None
    return w * sar_numeric(video) / h


def resolve_ratio(text, video):
    """'Originale' = current display ratio of the file (original_ratio); otherwise parse_ratio."""
    text = (text or "").strip()
    if text.lower() == "originale":
        return original_ratio(video)
    return parse_ratio(text)


def non_square_pixels(video):
    """(sar, dar) strings when the video has non-square pixels (SAR other than 1:1), else None."""
    sar = ((video or {}).get("sample_aspect_ratio") or "").strip()
    if not sar or sar in ("1:1", "0:1", "N/A"):
        return None
    return sar, (video.get("display_aspect_ratio") or "?")


def target_dims_even(iw, ih, ratio, mode, sar=1.0):
    """Same formulas and rounding as the ffmpeg expressions for crop / pad / stretch (see build_filters),
    to tell the user when the requested size is corrected to even numbers (needed by 4:2:0 encoders).
    Returns (raw_w, raw_h, final_w, final_h) or None. Same as the desktop dimensioni_target_pari."""
    if mode == "crop":
        w_raw = min(iw * sar, ih * ratio) / sar
        h_raw = min(ih, iw * sar / ratio)
        rnd = lambda v: 2 * math.floor(v / 2)
    elif mode == "pad":
        # pad can only add space: round up, never below the source size
        w_raw = max(iw * sar, ih * ratio) / sar
        h_raw = max(ih, iw * sar / ratio)
        rnd = lambda v: 2 * math.ceil(v / 2)
    elif mode == "stretch":
        # stretch always ends with SAR=1: the source SAR does not enter the calculation
        w_raw, h_raw = ih * ratio, ih
        rnd = lambda v: 2 * math.floor(v / 2)
    else:
        return None
    return w_raw, h_raw, rnd(w_raw), rnd(h_raw)


def ar_warnings(opts, video):
    """Messages for the command preview about the aspect-ratio choice: invalid ratio, "Originale" without
    a file, or a size corrected to even numbers (measured after the resolution cap)."""
    mode = opts.get("ar_mode")
    if not mode or mode == "none":
        return []
    text = opts.get("ar_ratio") or ""
    ratio = resolve_ratio(text, video)
    if not ratio:
        if text.strip().lower() == "originale":
            return ["Rapporto 'Originale' non disponibile: seleziona un file per usarlo."]
        return [f"Aspect ratio '{text}' non valido (usa es. 16:9 o 1.85): nessuna modifica applicata."]
    out = []
    w, h = (video or {}).get("width"), (video or {}).get("height")
    if mode in ("crop", "pad", "stretch") and w and h:
        capped = hw_cap_size(video, opts.get("resolution_cap"))
        iw, ih = capped if capped else (w, h)
        res = target_dims_even(iw, ih, ratio, mode, sar_numeric(video))
        # only when rounding really changes the size (622.2 -> 622 is not a correction)
        if res and (round(res[0]) != res[2] or round(res[1]) != res[3]):
            out.append(f"Il rapporto scelto richiederebbe {res[0]:.0f}x{res[1]:.0f}: corretto a "
                       f"{res[2]}x{res[3]} (servono numeri pari, richiesti dall'encoder).")
    return out


# Deinterlacing (bwdif): one output frame per frame (25 i -> 25 p), or one per field (25 i -> 50 p).
# Same values as the desktop app's DEINTERLACE_CHOICES.
DEINTERLACE_MODES = {"frame": "send_frame", "field": "send_field"}


def deinterlace_mode(opts):
    """bwdif mode chosen for the video, None when it does not apply (off, or video copied as it is)."""
    if opts.get("codec") == COPY_VIDEO:
        return None
    return DEINTERLACE_MODES.get(opts.get("deinterlace"))


def build_filters(opts, video, bake_ar=False):
    """bake_ar=True e usato SOLO dall'anteprima fotogramma. Crop/pad/stretch
    ridisegnano gia i pixel per davvero, quindi usano la stessa espressione sia
    per la conversione vera che per l'anteprima. 'dar' invece e solo un tag per
    i player (setdar, non ridisegna nulla) - un JPEG estratto non lo
    mostrerebbe, quindi SOLO in questo caso l'anteprima usa un filtro diverso
    che 'cuoce' fisicamente il rapporto ridimensionando la larghezza."""
    filters = []
    deint = deinterlace_mode(opts)
    if deint:
        # first in the chain: the fields must be rebuilt before any scaling (hw_plan() then keeps the other
        # filters in software)
        filters.append(f"bwdif=mode={deint}:parity=auto:deint=all")
    cap = opts.get("resolution_cap")
    if cap and video:
        w, h = video.get("width"), video.get("height")
        if w and h:
            portrait = h > w
            if portrait and w > cap:
                filters.append(f"scale={cap}:-2")
            elif not portrait and h > cap:
                filters.append(f"scale=-2:{cap}")
    fps = opts.get("fps")
    if fps and not bake_ar:
        filters.append(f"fps={fps}")
    flip = opts.get("flip")
    if flip == "h":
        filters.append("hflip")
    elif flip == "v":
        filters.append("vflip")

    ar_mode = opts.get("ar_mode")
    if ar_mode and ar_mode != "none":
        ratio = resolve_ratio(opts.get("ar_ratio", ""), video)
        if ratio:
            r = f"({ratio})"
            if ar_mode == "crop":
                # Ritaglia dal centro fino al rapporto scelto; "sar" e una
                # variabile nativa di ffmpeg (pixel non quadrati/anamorfico).
                filters.append(f"crop=w='2*trunc((min(iw*sar,ih*{r})/sar)/2)':"
                                f"h='2*trunc(min(ih,iw*sar/{r})/2)'")
            elif ar_mode == "pad":
                # Barre nere centrate fino al rapporto scelto, arrotonda per eccesso
                # (pad non puo mai scendere sotto le dimensioni sorgente).
                filters.append(f"pad=w='2*ceil((max(iw*sar,ih*{r})/sar)/2)':"
                                f"h='2*ceil(max(ih,iw*sar/{r})/2)':"
                                "x='(ow-iw)/2':y='(oh-ih)/2'")
            elif ar_mode == "dar":
                if bake_ar:
                    filters.append(f"scale=trunc(ih*{ratio}/2)*2:ih")
                else:
                    filters.append(f"setdar={ratio}")
            elif ar_mode == "stretch":
                # Come 'dar' ma cambia davvero i pixel: setsar=1 e fondamentale,
                # altrimenti ffmpeg ricalcola da solo un sar compensativo che
                # manterrebbe il DAR originale, vanificando la deformazione.
                filters.append(f"scale=w='2*trunc((ih*{r})/2)':h='2*trunc(ih/2)'")
                filters.append("setsar=1")
    return filters


def phone_tag_args(probe: dict, dst: Path) -> list:
    """`-movflags use_metadata_tags` when the source carries camera tags (com.android.manufacturer / model /
    capture.fps, com.apple.quicktime.*) and the output is mp4/mov: ffmpeg otherwise drops every non-standard tag when it
    writes those containers (mkv keeps them anyway). Date and GPS position are kept either way. Same rule as the
    desktop."""
    tags = (probe.get("format") or {}).get("tags") or {}
    if Path(dst).suffix.lower() in (".mp4", ".mov") and any(k.lower().startswith("com.") for k in tags):
        return ["-movflags", "use_metadata_tags"]
    return []


def build_maintenance_cmd(src: Path, dst: Path, opts: dict, probe: dict):
    """Remux puro (nessuna ricodifica) per le due utility 'fix tag' di MediaForge:
    fix_hvc1 corregge il tag HEVC (hev1 -> hvc1) per compatibilita Apple/QuickTime,
    fix_bitrate riscrive il tag BPS col bitrate REALE del video (packet-size, non stimato)."""
    mode = opts["mode"]
    cmd = [FFMPEG, "-y", "-i", str(src), "-c", "copy", "-map_metadata", "0"]
    if mode == "fix_hvc1":
        cmd += ["-tag:v", "hvc1"]
    elif mode == "fix_bitrate":
        _, _, _, duration = simplify_streams(probe)
        bitrate = real_video_bitrate(src, duration)
        # bitrate assente -> il tag viene solo svuotato (nessun valore
        # attendibile da scrivere). Svuota anche gli altri tag statistici
        # mkvmerge stantii (STATS_TAGS_MKV): senza, "-map_metadata 0" li
        # copierebbe tali e quali da src a dst, e con BPS ormai corretto
        # MediaInfo/mkvmerge tornerebbero comunque a calcolare il bitrate da
        # NUMBER_OF_BYTES/DURATION stantii.
        valore = str(bitrate) if bitrate else ""
        cmd += ["-metadata:s:v:0", f"BPS={valore}", "-metadata:s:v:0", f"BPS-eng={valore}"]
        for tag in STATS_TAGS_MKV:
            if tag not in ("BPS", "BPS-eng"):
                cmd += ["-metadata:s:v:0", f"{tag}="]
    cmd += phone_tag_args(probe, dst) + [str(dst)]
    return cmd


# Decodifica hardware QSV: codec e formati pixel supportati dalla iGPU dell'N150
# (4:2:0 a 8/10 bit). Altro (es. 4:2:2, 4:4:4, 12 bit) resta in software.
HW_DECODE_CODECS = {"h264", "hevc", "av1", "vp9", "mpeg2video", "vc1", "mjpeg"}
HW_DECODE_PIXFMTS = {"yuv420p", "yuvj420p", "yuv420p10le", "nv12", "p010le"}


def hw_cap_size(video, cap):
    """Dimensioni (pari) dopo il limite di risoluzione, come fa build_filters, oppure None."""
    w, h = video.get("width"), video.get("height")
    if not (cap and w and h):
        return None
    even = lambda v: max(2, int(round(v / 2.0)) * 2)
    if h > w:
        return (cap, even(h * cap / w)) if w > cap else None
    return (even(w * cap / h), cap) if h > cap else None


def hw_plan(opts: dict, video, filters):
    """'full' = decodifica+scaling su GPU (frame sempre in memoria video);
    'decode' = solo decodifica su GPU, filtri software (frame riportati in RAM);
    None = tutto software come prima."""
    if not video or opts.get("hw_accel") is False:
        return None
    if opts.get("codec", "hevc_qsv") not in ("hevc_qsv", "h264_qsv"):
        return None
    if video.get("codec_name") not in HW_DECODE_CODECS or video.get("pix_fmt") not in HW_DECODE_PIXFMTS:
        return None
    if not filters:
        return "full"
    if len(filters) == 1 and filters[0].startswith("scale=") and hw_cap_size(video, opts.get("resolution_cap")):
        return "full"
    return "decode"


# --- Film speed change: every frame is kept and played at another rate (25 -> 23.976 makes the film longer). Unlike
# the FPS choice, which drops frames and keeps the duration. Same rules as the desktop app (MediaForge.pyw).
SPEED_NONE = "As is"
SPEED_CHOICES = {SPEED_NONE: 1.0,      # playback speed applied to the film (new rate / old rate)
                 "25 → 23.976": 24000 / 1001 / 25, "25 → 24": 24 / 25,
                 "23.976 → 25": 25 * 1001 / 24000, "24 → 25": 25 / 24,
                 "24 → 23.976": 1000 / 1001, "23.976 → 24": 1001 / 1000}
SPEED_STARTS = {"25 → 23.976": "25/1", "25 → 24": "25/1", "23.976 → 25": "24000/1001", "24 → 25": "24/1",
                "24 → 23.976": "24/1", "23.976 → 24": "24000/1001"}
# source codec -> (encoder, name) of a re-encoded track; any other codec (DTS, TrueHD...) goes to AC-3 or AAC
SPEED_ENCODERS = {"aac": ("aac", "AAC"), "ac3": ("ac3", "AC-3"), "eac3": ("eac3", "E-AC-3"),
                  "mp3": ("libmp3lame", "MP3"), "opus": ("libopus", "Opus"), "flac": ("flac", "FLAC")}


def film_speed(opts: dict) -> float:
    """Playback speed chosen for the whole film, 1.0 when none applies (audio only, maintenance, video copied)."""
    if opts.get("audio_only") or opts.get("mode") in ("fix_hvc1", "fix_bitrate") or opts.get("codec") == COPY_VIDEO:
        return 1.0
    return SPEED_CHOICES.get(opts.get("speed"), 1.0)


def clock_seconds(text) -> float:
    """Seconds of a time as ffmpeg takes it: "90", "1:30" or "0:01:30.5". 0 when empty or not a time."""
    total = 0.0
    try:
        for part in str(text or "0").split(":"):
            total = total * 60 + float(part)
    except ValueError:
        return 0.0
    return total


def film_speed_rate(opts: dict, video: dict, speed: float):
    """Frame rate of the output as an exact fraction "num/den": source rate (or the FPS choice) times the speed."""
    base = str(opts.get("fps") or "")
    fields = 2 if not base and deinterlace_mode(opts) == "send_field" else 1
    base = base or (video or {}).get("r_frame_rate")
    try:
        rate = Fraction(base) * fields * Fraction(speed).limit_denominator(10000)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return f"{rate.numerator}/{rate.denominator}" if rate > 0 else None


def film_speed_warning(opts: dict, video: dict):
    """A message when the film is not at the frame rate the chosen speed change starts from, else None."""
    if film_speed(opts) == 1.0:
        return None
    try:
        start = float(Fraction(SPEED_STARTS[opts["speed"]]))
        real = float(Fraction(video["r_frame_rate"]))
        result = float(Fraction(film_speed_rate(opts, video, film_speed(opts))))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    if abs(real - start) <= 0.005:
        return None
    return (f"The film is at {real:.3f} fps, the speed change {opts['speed']} starts from {start:.3f} fps: "
            f"the result will be at {result:.3f} fps.")


def speed_audio_codec(stream: dict):
    """Encoder, bitrate in kbps (None = lossless) and name for an audio track that has to be re-encoded: the source's
    codec and declared bitrate when ffmpeg can write them, within the encoder's limits."""
    codec = stream.get("codec_name", "")
    channels = int(stream.get("channels") or 2)
    if codec.startswith("pcm_"):
        return codec, None, "PCM"
    encoder, name = SPEED_ENCODERS.get(codec) or (("ac3", "AC-3") if channels > 2 else ("aac", "AAC"))
    if encoder == "flac":
        return encoder, None, name
    kbps = (640 if encoder in ("ac3", "eac3") else 448) if channels > 2 else 192
    if codec in SPEED_ENCODERS:
        try:
            kbps = round(int(stream["bit_rate"]) / 1000)
        except (KeyError, TypeError, ValueError):
            pass
    limit = {"ac3": 640, "libmp3lame": 320, "libopus": 510, "eac3": 1536, "aac": 512}[encoder]
    return encoder, max(32, min(kbps, limit)), name


def speed_audio_filter(speed: float, keep_pitch: bool, sample_rate: int) -> str:
    if keep_pitch:
        return f"atempo={speed:.9f}"
    return f"asetrate={round(sample_rate * speed)},aresample={sample_rate}"     # like a tape


def film_speed_audio_args(opts: dict, audio: list, speed: float) -> list:
    """Codec, bitrate and filter of every audio track of a film whose speed changes (they cannot be copied).
    audio = the source streams in output order. "Copy" keeps codec and bitrate of the source as far as possible."""
    args = []
    fixed = opts.get("audio_mode", "copy")
    for n, stream in enumerate(audio):
        rate = int(stream.get("sample_rate") or 48000)
        if fixed in AUDIO_DEFAULT_BITRATE:
            encoder, kbps = fixed, opts.get("audio_bitrate") or AUDIO_DEFAULT_BITRATE[fixed]
        else:
            encoder, kbps, _name = speed_audio_codec(stream)
        args += [f"-c:a:{n}", encoder]
        if kbps:
            args += [f"-b:a:{n}", f"{kbps}k"]
        if fixed == "mp3":
            args += [f"-ar:a:{n}", "44100"]
        chain = speed_audio_filter(speed, opts.get("keep_pitch", True), rate)
        if encoder == "libopus" and int(stream.get("channels") or 2) == 6:
            chain += ",aformat=channel_layouts=5.1"     # libopus refuses the "5.1(side)" layout
        args += [f"-filter:a:{n}", chain]
        for tag in STATS_TAGS_MKV:
            args += [f"-metadata:s:a:{n}", f"{tag}="]
    return args


def film_speed_chapters(probe: dict, opts: dict, path: Path):
    """Writes the chapters of the source at their new times in an ffmetadata file (ffmpeg has no option to scale
    them) and returns its path; None when there is no speed change or there are no chapters."""
    speed = film_speed(opts)
    chapters = probe.get("chapters") or []
    if speed == 1.0 or not chapters:
        return None
    first = clock_seconds(opts.get("start"))
    length = clock_seconds(opts.get("duration")) or None
    lines = [";FFMETADATA1"]
    for c in chapters:
        start, end = float(c["start_time"]) - first, float(c["end_time"]) - first
        if length is not None:
            end = min(end, length)
        start = max(start, 0.0)
        if end <= start:
            continue
        lines += ["[CHAPTER]", "TIMEBASE=1/1000", f"START={round(start / speed * 1000)}",
                  f"END={round(end / speed * 1000)}"]
        title = (c.get("tags") or {}).get("title")
        if title:
            for ch in "\\=;#\n":
                title = title.replace(ch, "\\" + ch)
            lines.append(f"title={title}")
    if len(lines) == 1:
        return None
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def build_cmd(src: Path, dst: Path, opts: dict, probe: dict, hw: bool = True):
    if opts.get("mode") in ("fix_hvc1", "fix_bitrate"):
        return build_maintenance_cmd(src, dst, opts, probe)

    video, audio, subs, _ = simplify_streams(probe)
    cmd = [FFMPEG, "-y"]
    plan = hw_plan(opts, video, build_filters(opts, video)) if (hw and not opts.get("audio_only")) else None
    if plan == "full":
        cmd += ["-hwaccel", "qsv", "-hwaccel_output_format", "qsv"]
    elif plan == "decode":
        # fotogrammi decodificati dalla GPU, riportati in RAM (hwdownload) prima dei filtri software
        cmd += ["-hwaccel", "qsv", "-hwaccel_output_format", "qsv"]
    if opts.get("start"):
        cmd += ["-ss", opts["start"]]
    cmd += ["-i", str(src)]
    speed = film_speed(opts)
    subs_input = chapters_input = None
    if speed != 1.0:
        # Subtitles are taken from the film opened a second time with its timestamps scaled: they are copied, only
        # retimed. The chapters come from a file written beforehand (film_speed_chapters), if any.
        n_inputs = 1
        picked = opts.get("sub_indices")
        if opts.get("subs_mode", "copy") not in ("no", "mux") and (subs if picked is None else picked):
            if opts.get("start"):
                cmd += ["-ss", opts["start"]]
            cmd += ["-itsscale", f"{1 / speed:.12f}", "-i", str(src)]
            subs_input, n_inputs = n_inputs, n_inputs + 1
        if opts.get("speed_chapters") and opts.get("pass_num") != 1:
            cmd += ["-i", str(opts["speed_chapters"])]
            chapters_input = n_inputs
    if opts.get("duration"):
        # -t limits the OUTPUT: the chosen portion of the source lasts duration / speed there
        cmd += ["-t", f"{clock_seconds(opts['duration']) / speed:.3f}" if speed != 1.0 else opts["duration"]]

    # Un trim (-ss/-t) invalida i tag statistici mkvmerge (STATS_TAGS_MKV)
    # anche su uno stream lasciato in "copia": ffmpeg ricalcola da solo
    # DURATION in base al contenuto realmente scritto, ma NON tocca
    # BPS/NUMBER_OF_BYTES/NUMBER_OF_FRAMES, che restano quelli dell'INTERO
    # file sorgente (verificato sulla versione desktop: estraendo 4s da un
    # file di 12s con audio in copia, NUMBER_OF_BYTES/BPS restavano quelli
    # dei 12s originali, calcolando un bitrate dichiarato ~3 volte troppo
    # alto). Vanno quindi svuotati anche qui, non solo quando l'audio viene
    # ricodificato.
    trim_attivo = bool(opts.get("start")) or bool(opts.get("duration"))

    if opts.get("audio_only"):
        a_idx = opts.get("audio_index", 0)
        cmd += ["-map", f"0:a:{a_idx}", "-map_metadata", "0", "-vn"]
        audio_mode = opts.get("audio_mode", "aac")
        cmd += audio_codec_args(audio_mode, opts.get("audio_bitrate"))
        if audio_mode != "copy" or trim_attivo:
            # Vedi STATS_TAGS_MKV: "-map_metadata 0" copierebbe alla cieca i
            # tag statistici del sorgente anche col nuovo bitrate fisso scelto
            # qui, o anche in copia se un trim ha cambiato la durata reale.
            for tag in STATS_TAGS_MKV:
                cmd += ["-metadata:s:a:0", f"{tag}="]
        cmd += [str(dst)]
        return cmd

    cmd += ["-map", "0:v:0"]

    audio_indices = opts.get("audio_indices")
    if audio_indices is None:
        if audio:
            cmd += ["-map", "0:a?"]
        n_audio_out = len(audio)
    else:
        for i in audio_indices:
            cmd += ["-map", f"0:a:{i}"]
        n_audio_out = len(audio_indices)

    # "mux" (vedi build_postmux_subs_cmd/run_encode): i sottotitoli vanno
    # esclusi anche qui dalla codifica principale, come "no" - vengono
    # aggiunti dopo con un remux separato, non durante questo passaggio.
    subs_mode = opts.get("subs_mode", "copy")
    escludi_subs = subs_mode in ("no", "mux")
    sub_indices = opts.get("sub_indices")
    if not escludi_subs:
        if sub_indices is None:
            if subs:
                cmd += ["-map", f"{subs_input or 0}:s?"]
        else:
            for i in sub_indices:
                cmd += ["-map", f"{subs_input or 0}:s:{i}"]

    codec = opts.get("codec", "hevc_qsv")
    copy_video = codec == COPY_VIDEO   # "Copia originale": the video stream is passed through, no filter applies
    filters = [] if copy_video else build_filters(opts, video)
    if plan == "decode":
        ten = "10" in str(video.get("pix_fmt"))
        filters = ["hwdownload", "format=p010le" if ten else "format=nv12"] + filters
    if plan == "full" and filters:
        # unico filtro = limite di risoluzione: scaling sulla GPU (scale_qsv)
        size = hw_cap_size(video, opts.get("resolution_cap"))
        filters = [f"scale_qsv=w={size[0]}:h={size[1]}"]
    if speed != 1.0:
        filters = filters + [f"setpts=PTS/{speed:.12f}"]     # only timestamps: works on GPU frames too
    if filters:
        cmd += ["-vf", ",".join(filters)]
    if speed != 1.0:
        rate = film_speed_rate(opts, video, speed)
        if rate:
            cmd += ["-r", rate]         # one output frame per source frame at the new rate (none dropped or doubled)

    quality = str(opts.get("quality", 23))
    preset = opts.get("preset") if opts.get("preset") in PRESETS else None
    # Target average bitrate (single-pass VBR) instead of constant quality when
    # opts["bitrate_kbps"] is set; same behaviour as the desktop app.
    bitrate = None if copy_video else opts.get("bitrate_kbps")
    rate = ["-b:v", f"{int(bitrate)}k"] if bitrate else None
    if copy_video:
        cmd += ["-c:v", "copy"]
        if dst.suffix.lower() == ".mp4" and video and video.get("codec_name") == "hevc":
            cmd += ["-tag:v", "hvc1"]   # QuickTime/Apple needs hvc1 for HEVC in mp4
    elif codec in ("hevc_qsv", "h264_qsv"):
        cmd += ["-c:v", codec] + (rate or ["-global_quality", quality])
        if preset:
            cmd += ["-preset", preset]
        if opts.get("look_ahead", True):
            cmd += ["-look_ahead", "1"]
    elif codec == "libx265":
        cmd += ["-c:v", "libx265"] + (rate or ["-crf", quality]) + ["-preset", preset or "medium"]
    else:
        cmd += ["-c:v", codec] + (rate or ["-global_quality", quality])
    if opts.get("pass_num") and not copy_video:
        # 2-pass (libx265 only, see run_encode): same command for both passes
        cmd += ["-pass", str(opts["pass_num"]), "-passlogfile", str(opts["passlog"])]

    # Tag hvc1 = compatibilita Apple/QuickTime per HEVC dentro un contenitore mp4
    if codec in ("hevc_qsv",) and dst.suffix.lower() == ".mp4":
        cmd += ["-tag:v", "hvc1"]

    # Di norma il video e' ricodificato: vedi STATS_TAGS_MKV, "-map_metadata 0" copierebbe
    # alla cieca i tag statistici del sorgente anche al nuovo bitrate/peso. Con "Copia originale"
    # i tag restano validi (stesso flusso), a meno di un trim che ne cambia la durata reale.
    if not copy_video or trim_attivo:
        for tag in STATS_TAGS_MKV:
            cmd += ["-metadata:s:v:0", f"{tag}="]

    # Annota i parametri di codifica usati (encoder/CRF, look-ahead, ed ogni
    # filtro/impostazione applicata rispetto ai default - risoluzione, aspect
    # ratio, fps, flip, poi l'audio piu' sotto): utile per ricordarsi in
    # futuro come e' stato prodotto il file senza doverlo ririlevare da
    # MediaInfo. Stessa idea della versione desktop (github.com/milanone/MediaForge).
    if copy_video:
        nota_codifica = ["video copy"]
    else:
        nota_codifica = [f"{codec} " + (f"bitrate={int(bitrate)}k" + (" 2-pass" if opts.get("pass_num") else "")
                                        if bitrate else f"CRF={quality}")]
    if not copy_video and opts.get("look_ahead", True) and codec not in ("libx265",):
        nota_codifica.append("look-ahead")
    if not copy_video and opts.get("resolution_cap"):
        nota_codifica.append(f"max {opts['resolution_cap']}p")
    ar_mode = "none" if copy_video else (opts.get("ar_mode") or "none")
    if ar_mode != "none":
        nota_codifica.append(f"{ar_mode} {opts.get('ar_ratio', '')}".strip())
    if deinterlace_mode(opts):
        nota_codifica.append(f"deinterlace bwdif {deinterlace_mode(opts)}")
    if not copy_video and opts.get("fps"):
        nota_codifica.append(f"fps={opts['fps']}")
    if not copy_video and opts.get("flip") == "h":
        nota_codifica.append("hflip")
    elif not copy_video and opts.get("flip") == "v":
        nota_codifica.append("vflip")

    audio_mode = opts.get("audio_mode", "copy")
    if speed != 1.0:
        nota_codifica.append(f"speed {opts['speed']}".replace("\u2192", "->")
                             + ("" if opts.get("keep_pitch", True) else ", pitch follows"))
        chosen = audio if audio_indices is None else [audio[i] for i in audio_indices if 0 <= i < len(audio)]
        if opts.get("pass_num") != 1:       # pass 1 writes no audio
            cmd += film_speed_audio_args(opts, chosen, speed)
        if chosen:
            nota_codifica.append("audio re-encoded")
    else:
        cmd += audio_codec_args(audio_mode, opts.get("audio_bitrate"))
    if speed == 1.0 and (audio_mode != "copy" or trim_attivo):
        for i in range(n_audio_out):
            for tag in STATS_TAGS_MKV:
                cmd += [f"-metadata:s:a:{i}", f"{tag}="]
    if speed == 1.0 and audio_mode != "copy":
        bitrate_audio = opts.get("audio_bitrate") or AUDIO_DEFAULT_BITRATE.get(audio_mode)
        nota_codifica.append(f"audio {audio_mode} {bitrate_audio}k".strip())

    cmd += ["-metadata:s:v:0", f"ENCODING_SETTINGS={', '.join(nota_codifica)}"]

    if not escludi_subs and subs:
        if dst.suffix.lower() == ".mp4":
            # Il muxer mp4 accetta SOLO sottotitoli testuali "mov_text": codec
            # come ass/ssa/subrip fanno fallire l'INTERA conversione (file di
            # 0 byte), non solo il flusso sottotitoli - quindi si forza sempre,
            # a prescindere da "copy"/"srt" (stesso comportamento di MediaForge desktop).
            cmd += ["-c:s", "mov_text"]
        elif subs_mode == "srt":
            cmd += ["-c:s", "srt"]
        else:
            cmd += ["-c:s", "copy"]
        if speed != 1.0:
            for n in range(len(subs) if sub_indices is None else len(sub_indices)):
                for tag in STATS_TAGS_MKV:
                    cmd += [f"-metadata:s:s:{n}", f"{tag}="]

    cmd += ["-map_metadata", "0"]
    if speed != 1.0:
        # never the source's own chapters here: their times would be wrong in the retimed film
        cmd += ["-map_chapters", str(chapters_input) if chapters_input is not None else "-1"]
    if opts.get("pass_num") != 1:
        cmd += phone_tag_args(probe, dst)
    if opts.get("pass_num") == 1:
        # pass 1: analysis only, nothing is written (audio and subtitles are not needed)
        cmd += ["-an", "-sn", "-f", "null", os.devnull]
    else:
        cmd += [str(dst)]
    return cmd


def build_postmux_subs_cmd(encoded_path: Path, src: Path, probe: dict, opts: dict, dst: Path,
                            warnings: list = None) -> list:
    """Aggiunge (remux puro, "-c copy", nessuna ricodifica) i sottotitoli del
    sorgente originale a un file gia' codificato SENZA sottotitoli: secondo
    passaggio della modalita' "Muxa a fine codifica" (subs_mode=="mux", vedi
    build_cmd) - input 0 e' il file gia' codificato (video/audio), input 1 e'
    il sorgente originale, da cui si rimappano solo gli stream sottotitoli.
    Usato sia dalla scelta manuale dell'utente sia dal recupero automatico
    dopo uno stallo (vedi run_encode): tenere i sottotitoli fuori dal
    passaggio di codifica vero e proprio - piu' lento e piu' esposto a stalli
    su timestamp corrotti - e aggiungerli qui con un remux separato, piu'
    veloce perche' non deve interlacciare anche video/audio da ricodificare.
    Applica lo stesso -ss/-t della codifica principale (opts) anche qui, sul
    sorgente da cui vengono presi i sottotitoli: altrimenti, con un trim
    attivo, arriverebbero integrali (l'intero file) invece che tagliati
    quanto video/audio. Stesso approccio della versione desktop
    (github.com/milanone/MediaForge)."""
    _, _, subs, _ = simplify_streams(probe)
    sub_indices = opts.get("sub_indices")
    idxs = list(range(len(subs))) if sub_indices is None else sub_indices

    speed = film_speed(opts)
    cmd = [FFMPEG, "-y", "-i", str(encoded_path)]
    if opts.get("start"):
        cmd += ["-ss", opts["start"]]
    if speed != 1.0:
        cmd += ["-itsscale", f"{1 / speed:.12f}"]
    cmd += ["-i", str(src)]
    if opts.get("duration"):
        cmd += ["-t", f"{clock_seconds(opts['duration']) / speed:.3f}" if speed != 1.0 else opts["duration"]]
    cmd += ["-map", "0", "-map_metadata", "0"]
    if speed != 1.0:
        cmd += ["-map_chapters", "0"]     # the retimed ones of the encoded file, never the source's
    for i in idxs:
        cmd += ["-map", f"1:s:{i}"]
    cmd += ["-c", "copy"]

    if idxs:
        sub_codec = "copy"
        if dst.suffix.lower() == ".mp4":
            codecs = {subs[i].get("codec_name") for i in idxs if i < len(subs)} - {"mov_text"}
            if codecs:
                sub_codec = "mov_text"
                if warnings is not None:
                    nomi = ", ".join(sorted(codecs))
                    warnings.append(
                        f"Sottotitoli {nomi} non supportati dal contenitore mp4: "
                        "conversione forzata in mov_text (perde lo styling avanzato "
                        "ASS/SSA, mantiene testo e timing).")
        cmd += ["-c:s", sub_codec]

    cmd += phone_tag_args(probe, dst)       # this remux would otherwise drop the camera tags again
    cmd.append(str(dst))
    return cmd


TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+)\.(\d+)")

# ffmpeg's progress line, e.g.
#   frame=23183 fps= 54 q=-0.0 size=  257792KiB time=00:16:05.79 bitrate=2186.6kbits/s speed=2.27x
# fps = encoding speed (frames per second of work), speed = media seconds per second of work (fps / source fps),
# bitrate = cumulative average since the start (size / time), q = quantizer, "-0.0" = not reported (hardware encoders,
# libx265): not shown. Fields can be "N/A" (e.g. size with the null muxer).
_FIELD_RE = re.compile(r"(frame|fps|size|Lsize|time|bitrate|speed)=\s*(\S+)")
_SIZE_RE = re.compile(r"([\d.]+)\s*(B|kB|KiB|mB|MiB|gB|GiB)")
_SIZE_MULT = {"B": 1, "kB": 1024, "KiB": 1024, "mB": 1024 ** 2, "MiB": 1024 ** 2, "gB": 1024 ** 3, "GiB": 1024 ** 3}
HISTORY_STEP = 10       # seconds between the samples kept for the charts
HISTORY_MAX = 4000      # about 11 hours of job


def parse_progress_line(line):
    """Numbers of an ffmpeg progress line as a dict (frame, fps, size_bytes, time_s, bitrate_kbps, speed; None when
    "N/A"), or None if the line is not a progress line."""
    if "frame=" not in line or "time=" not in line:
        return None
    raw = {k: v for k, v in _FIELD_RE.findall(line)}
    out = {"frame": None, "fps": None, "size_bytes": None, "time_s": None, "bitrate_kbps": None, "speed": None}
    try:
        if raw.get("frame", "N/A") != "N/A":
            out["frame"] = int(raw["frame"])
        if raw.get("fps", "N/A") != "N/A":
            out["fps"] = float(raw["fps"])
        size = raw.get("size") or raw.get("Lsize")
        m = _SIZE_RE.fullmatch(size) if size else None
        if m:
            out["size_bytes"] = int(float(m.group(1)) * _SIZE_MULT[m.group(2)])
        m = TIME_RE.fullmatch("time=" + raw["time"]) if raw.get("time") else None
        if m:
            h, mnt, sec, frac = m.groups()
            out["time_s"] = int(h) * 3600 + int(mnt) * 60 + int(sec) + float("0." + frac)
        b = raw.get("bitrate", "")
        if b.endswith("kbits/s"):
            out["bitrate_kbps"] = float(b[:-7])
        sp = raw.get("speed", "")
        if sp.endswith("x") and sp[:-1] not in ("", "N/A"):
            out["speed"] = float(sp[:-1])
    except (ValueError, KeyError):
        return None
    return out


def record_progress(job, st):
    """Keep the latest numbers in job["stats"] and, every HISTORY_STEP seconds, a sample in job["history"]
    (for the charts). The instantaneous bitrate is measured on the last ~20 s because ffmpeg's own "bitrate" is
    the average since the start and the output size grows in coarse steps."""
    job["stats"] = st
    now = time.time()
    if now - job.get("_hist_t", 0) < HISTORY_STEP:
        return
    # ffmpeg's size= and bitrate= are those of the whole file: take the (constant) audio off to get the video
    audio = job.get("audio_kbps") or 0
    hist = job.setdefault("history", [])
    if len(hist) >= HISTORY_MAX:
        return
    job["_hist_t"] = now
    inst = None
    ref = next((h for h in reversed(hist[-3:]) if h.get("pass") == job.get("pass_no", 1)), None)
    ref = hist[-3] if len(hist) >= 3 and hist[-3].get("pass") == job.get("pass_no", 1) else ref
    # ffmpeg can print time=N/A in the first lines (e.g. after -ss): the reference sample may have no time
    if (ref and st["time_s"] is not None and st["size_bytes"] is not None and ref.get("size") is not None
            and ref.get("time_s") is not None):
        dt = st["time_s"] - ref["time_s"]
        if dt > 1:
            inst = max(0.0, (st["size_bytes"] - ref["size"]) * 8 / dt / 1000 - audio)
    avg = max(0.0, st["bitrate_kbps"] - audio) if st["bitrate_kbps"] is not None else None
    hist.append({"t": round(now - job.get("started_at", now), 1), "pass": job.get("pass_no", 1),
                 "time_s": st["time_s"], "fps": st["fps"], "speed": st["speed"],
                 "avg_kbps": avg, "inst_kbps": inst, "size": st["size_bytes"]})

STALL_TIMEOUT = 8.0  # secondi senza che "time=" avanzi prima di considerare lo stallo


# ffmpeg lines that mean the GPU decoder is dropping frames even though ffmpeg would exit with success
# (seen on the desktop app with d3d11va + AV1: 31% of the frames lost, A/V out of sync).
GPU_DECODE_ERRORS = ("Static surface pool size exceeded", "Error submitting packet to decoder",
                     "get_buffer() failed")


def run_ffmpeg_watchdog(cmd, job, duration, watch_gpu=False) -> str:
    """Lancia UN tentativo ffmpeg e ne segue l'esito, inoltrando le righe al
    log del job. Oltre alla cancellazione manuale (job["cancel_requested"],
    vedi /api/stop) e al codice di uscita, rileva uno STALLO: se "time=" non
    avanza per STALL_TIMEOUT secondi il processo viene considerato bloccato e
    terminato - non e' un errore ffmpeg con un codice di uscita, il processo
    resta vivo (a volte continuando a stampare righe, ferme o incoerenti) ma
    non avanza piu'. Il caso tipico e' un flusso sottotitoli con timestamp
    corrotto che manda in crisi il buffer di interleaving del muxer (vedi
    run_encode, che in quel caso riprova escludendo i sottotitoli) - stesso
    problema e stessa diagnosi della versione desktop
    (github.com/milanone/MediaForge, esegui_ffmpeg_con_watchdog).
    La lettura di stderr avviene in un thread separato: leggerla riga per
    riga in questo stesso ciclo bloccherebbe il controllo periodico dello
    stallo proprio nel caso che deve rilevare, quello in cui non arriva piu'
    nessuna riga. Ritorna "ok"/"cancelled"/"stalled"/"error"/"finished".
    watch_gpu: se una riga di ffmpeg segnala che il decoder GPU scarta fotogrammi, NON si ferma nulla (qui la
    codifica software e' lentissima, la scelta e' dell'utente): si alza job["gpu_warning"] e la pagina chiede se
    continuare, interrompere o riprovare in software (job["retry_software"] -> esito "retry_software").
    "finished" = chiusura pulita su richiesta (job["finish_requested"], vedi
    /api/finish): si manda "q" a ffmpeg, che finisce i fotogrammi in coda e
    scrive la chiusura del contenitore, cosi' il file parziale e' riproducibile
    (come "Stop and keep file" della versione desktop). stdin e' quindi una pipe."""
    proc = subprocess.Popen(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        text=True, stdin=subprocess.PIPE,
    )
    job["proc"] = proc

    line_q = queue.Queue()

    def reader():
        for line in proc.stderr:
            line_q.put(line.rstrip())
        line_q.put(None)  # sentinella: stderr chiuso, il processo ha finito

    threading.Thread(target=reader, daemon=True).start()

    last_progress = time.monotonic()
    last_time_val = None
    outcome = "ok"
    finish_sent = None  # instant "q" was sent
    while True:
        if job.get("finish_requested") and finish_sent is None and not job.get("cancel_requested"):
            try:
                proc.stdin.write("q")
                proc.stdin.flush()
            except OSError:
                pass
            finish_sent = time.monotonic()
            outcome = "finished"
            job["log"].append("Chiusura pulita del file in corso...")
        if finish_sent is not None and time.monotonic() - finish_sent > 30:
            # ffmpeg did not close within 30 s: the file cannot be trusted
            proc.terminate()
            outcome = "cancelled"
            break
        if job.get("cancel_requested"):
            proc.terminate()
            outcome = "cancelled"
            break
        if watch_gpu and job.get("retry_software"):
            proc.terminate()
            outcome = "retry_software"
            break
        # Controllato ad OGNI giro, non solo quando la coda resta vuota: uno
        # stallo reale puo' comunque continuare a produrre un flusso fitto di
        # righe non di progresso, quindi il timeout della get() da solo non
        # basterebbe a rilevarlo.
        if finish_sent is None and time.monotonic() - last_progress > STALL_TIMEOUT:
            proc.terminate()
            outcome = "stalled"
            break
        try:
            line = line_q.get(timeout=1.0)
        except queue.Empty:
            continue
        if line is None:
            break
        if not line:
            continue
        m = TIME_RE.search(line)
        if m and m.group(0) != last_time_val:
            last_time_val = m.group(0)
            last_progress = time.monotonic()
            if duration:
                h, mnt, s, frac = m.groups()
                cur = int(h) * 3600 + int(mnt) * 60 + int(s) + float("0." + frac)
                job["progress"] = max(0, min(100, round(cur / duration * 100, 1)))
        stats = parse_progress_line(line)
        if stats:
            record_progress(job, stats)
            continue
        job["log"].append(line)
        job["log"] = job["log"][-300:]
        if watch_gpu and not job.get("gpu_warning") and any(pat in line for pat in GPU_DECODE_ERRORS):
            job["gpu_warning"] = True
            job["log"].append("ATTENZIONE: il decoder GPU sta scartando fotogrammi, il file risultera' danneggiato.")

    proc.wait()
    if outcome == "finished" and proc.returncode not in (0, 255):
        outcome = "error"
    if outcome == "ok" and proc.returncode != 0:
        outcome = "error"
    return outcome


def run_encode(job_id, src_path: Path, dst_path: Path, opts: dict, probe: dict):
    job = jobs[job_id]
    _, _, _, duration = simplify_streams(probe)
    if opts.get("duration"):
        try:
            duration = float(opts["duration"])
        except ValueError:
            pass
    if duration:
        duration = duration / film_speed(opts)     # progress and bitrate refer to the output
    job["duration"] = duration
    audio_kbps = audio_output_kbps(opts, probe)   # subtracted from ffmpeg's whole-file bitrate (see record_progress)
    job["audio_kbps"] = audio_kbps

    # Solo gli encode "normali" (non audio-only, non maintenance) hanno
    # sottotitoli nel percorso principale - la logica "muxa dopo"/"riprova
    # senza sottotitoli in caso di stallo" ha senso solo li'.
    can_defer_subs = not opts.get("audio_only") and opts.get("mode") not in ("fix_hvc1", "fix_bitrate")
    subs_mode = opts.get("subs_mode", "copy")
    defer_subs = can_defer_subs and subs_mode == "mux"
    retried_for_stall = False
    use_hw = True

    # 2-pass: only libx265 (QSV has no 2nd pass), only with a target bitrate. Pass 1 is analysis
    # (no output, subtitles excluded); pass 2 then runs through the normal loop below.
    pass_dir = None
    if (opts.get("two_pass") and opts.get("bitrate_kbps") and opts.get("codec") == "libx265"
            and can_defer_subs):
        pass_dir = Path(tempfile.mkdtemp(prefix="mediaforge_pass_"))
        opts = dict(opts, passlog=str(pass_dir / "pass"))
        cmd1 = build_cmd(src_path, dst_path, dict(opts, pass_num=1, subs_mode="no"), probe, hw=False)
        job["log"].append("Passata 1/2 (analisi)")
        job["cmd"] = " ".join(cmd1)
        job["audio_kbps"] = 0          # pass 1 writes no audio (-an)
        outcome1 = run_ffmpeg_watchdog(cmd1, job, duration)
        if outcome1 in ("cancelled", "finished"):
            job["status"] = "cancelled"
            shutil.rmtree(pass_dir, ignore_errors=True)
            return
        if outcome1 != "ok":
            job["status"] = "error"
            shutil.rmtree(pass_dir, ignore_errors=True)
            return
        job["log"].append("Passata 2/2 (codifica)")
        job["audio_kbps"] = audio_kbps
        job["pass_no"] = 2
        job["progress"] = 0
        opts = dict(opts, pass_num=2)

    chapters_dir = None
    try:
        if film_speed(opts) != 1.0 and probe.get("chapters"):
            chapters_dir = Path(tempfile.mkdtemp(prefix="mediaforge_chapters_"))
            opts = dict(opts, speed_chapters=film_speed_chapters(probe, opts, chapters_dir / "chapters.txt"))
        while True:
            opts_attempt = dict(opts, subs_mode="no") if defer_subs else opts
            dst_attempt = (dst_path.with_name(f".{dst_path.stem}.novosub{dst_path.suffix}")
                            if defer_subs else dst_path)

            cmd = build_cmd(src_path, dst_attempt, opts_attempt, probe, hw=use_hw)
            job["cmd"] = " ".join(cmd)
            hw_used = "-hwaccel" in cmd
            if hw_used:
                job["log"].append("Accelerazione GPU: decodifica" +
                                   (" + scaling" if "scale_qsv" in " ".join(cmd) else "") + " su QSV" +
                                   (" (filtri in software)" if "hwdownload" in " ".join(cmd) else "") + ".")

            outcome = run_ffmpeg_watchdog(cmd, job, duration, watch_gpu=hw_used)

            if outcome == "cancelled":
                job["status"] = "cancelled"
                dst_attempt.unlink(missing_ok=True)
                return

            if outcome == "retry_software":
                # chosen by the user in the page after the GPU decoder warning
                job["log"].append("Riprovo tutto in software su richiesta (molto piu' lento).")
                dst_attempt.unlink(missing_ok=True)
                job["gpu_warning"] = False
                job["retry_software"] = False
                job["progress"] = 0
                use_hw = False
                continue

            if hw_used and outcome in ("error", "stalled"):
                job["log"].append("Decodifica/scaling su GPU non riusciti: riprovo tutto in software.")
                dst_attempt.unlink(missing_ok=True)
                use_hw = False
                continue

            if outcome == "stalled":
                if can_defer_subs and not defer_subs and not retried_for_stall and subs_mode != "no":
                    job["log"].append(
                        f"Codifica bloccata da oltre {STALL_TIMEOUT:.0f}s (probabile problema "
                        "di timestamp nei sottotitoli): riprovo escludendoli, verranno "
                        "riaggiunti con un remux separato a fine codifica.")
                    dst_attempt.unlink(missing_ok=True)
                    defer_subs = True
                    retried_for_stall = True
                    continue
                job["log"].append(f"Codifica bloccata da oltre {STALL_TIMEOUT:.0f}s (stallo).")
                job["status"] = "error"
                dst_attempt.unlink(missing_ok=True)
                return

            if outcome == "error":
                job["status"] = "error"
                dst_attempt.unlink(missing_ok=True)
                return

            # outcome == "ok" or "finished" (clean stop on request: keep the partial file)
            partial = outcome == "finished"
            if partial and defer_subs:
                job["log"].append("Sottotitoli non aggiunti al file parziale.")
                os.replace(dst_attempt, dst_path)
            if defer_subs and not partial:
                warnings = []
                postmux_cmd = build_postmux_subs_cmd(dst_attempt, src_path, probe, opts, dst_path, warnings)
                for w in warnings:
                    job["log"].append(f"Avviso: {w}")
                job["log"].append("$ (aggiunta sottotitoli) " + " ".join(postmux_cmd))
                try:
                    r = subprocess.run(postmux_cmd, capture_output=True, text=True,
                                        timeout=600, stdin=subprocess.DEVNULL)
                except Exception as e:
                    job["status"] = "error"
                    job["log"].append(str(e))
                    dst_attempt.unlink(missing_ok=True)
                    return
                dst_attempt.unlink(missing_ok=True)
                if r.returncode != 0:
                    job["status"] = "error"
                    job["log"].append((r.stderr or "")[-2000:])
                    dst_path.unlink(missing_ok=True)
                    return

            if dst_path.exists():
                if partial:
                    job["partial"] = True
                    job["log"].append("Fermata su richiesta: file parziale conservato.")
                else:
                    job["progress"] = 100
                out_duration = float(ffprobe_json(dst_path).get("format", {}).get("duration") or 0) or duration
                job["output_bitrate"] = real_video_bitrate(dst_path, out_duration)
                job["output_size"] = dst_path.stat().st_size
                job["_csv_thread"] = threading.Thread(target=save_bitrate_csv, args=(job,), daemon=True)
                job["_csv_thread"].start()
                # last: the status poll must not see "done" before bitrate/size are set
                job["status"] = "done"
            else:
                job["status"] = "error"
            return
    except Exception as e:
        job["status"] = "error"
        job["log"].append(str(e))
    finally:
        if pass_dir:
            shutil.rmtree(pass_dir, ignore_errors=True)
        if chapters_dir:
            shutil.rmtree(chapters_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# "Predict bitrate": a few short test encodes with the current settings (same rules as the desktop app,
# MediaForge.pyw: predict_start_times / parse_start_times / summarize_bitrates / predict_bitrate)
# ---------------------------------------------------------------------------
PREDICT_MAX_CLIPS = 20   # same as the desktop app; the clip length can go down to 0.1 min
PREDICT_DEFAULT_CLIPS = 10        # proposed by default (2026-11-15), as in the desktop app: 10 clips of 0.5 min
PREDICT_DEFAULT_CLIP_MIN = 0.5
PREDICT_EDGE = 0.05 # random clips stay inside 5%..95% of the film (no opening titles / end credits)


def predict_start_times(duration, n, clip_sec, rng=None):
    """Start times (s) of n clips, random but spread out: the usable range (5%..95% of the film, clip length
    included) is cut in n equal bins and one start is drawn inside each bin."""
    rng = rng or random
    lo = duration * PREDICT_EDGE
    hi = duration * (1 - PREDICT_EDGE) - clip_sec
    if n < 1 or duration <= clip_sec:
        return [0.0]
    if hi <= lo:
        return [max(0.0, (duration - clip_sec) / 2)]
    width = (hi - lo) / n
    return [lo + width * i + rng.uniform(0, width) for i in range(n)]


def parse_start_times(text, duration, clip_sec):
    """Start times typed by the user: comma-separated, each in minutes (13, 20.5) or mm:ss / h:mm:ss.
    Returns seconds; raises ValueError with a message for the user if one is invalid or the clip would run
    past the end of the file."""
    out = []
    for token in (t.strip() for t in str(text).replace(";", ",").split(",")):
        if not token:
            continue
        try:
            if ":" in token:
                secs = 0.0
                for part in token.split(":"):
                    secs = secs * 60 + float(part)
            else:
                secs = float(token) * 60
        except ValueError:
            raise ValueError(f"'{token}' non e' un tempo: usa i minuti (13 o 20.5) oppure mm:ss")
        if secs < 0 or secs + clip_sec > duration + 0.5:
            raise ValueError(f"'{token}': lo spezzone da {clip_sec / 60:g} min non sta in un file da "
                             f"{duration / 60:.1f} min")
        out.append(secs)
    if not out:
        raise ValueError("Scrivi almeno un punto di partenza (minuti, separati da virgola)")
    return out


def summarize_bitrates(kbps, duration):
    """Mean/min/max of the measured clip bitrates and the video size that the mean predicts for the whole
    file (MB = 2^20 bytes; audio and subtitles are not included)."""
    mean = sum(kbps) / len(kbps)
    return {"mean": mean, "min": min(kbps), "max": max(kbps),
            "size_mb": mean * 1000 * duration / 8 / 1_048_576}


def predict_sample_opts(opts, start, clip_sec):
    """Options of one test clip: same video settings as the real encode, but only the video stream, a short
    trim, no subtitles and no target bitrate (it is a quality/CRF prediction)."""
    return dict(opts, start=f"{start:.2f}", duration=f"{clip_sec:.2f}", audio_indices=[], sub_indices=[],
                subs_mode="no", bitrate_kbps=None, two_pass=False, audio_only=False, mode=None,
                container="mkv")


def run_predict(job_id, src_path: Path, opts: dict, probe: dict, starts, clip_sec):
    job = jobs[job_id]
    pred = job["predict"]
    _, _, _, duration = simplify_streams(probe)
    tmpdir = Path(tempfile.mkdtemp(prefix="mediaforge_predict_"))
    use_hw = True
    try:
        for i, start in enumerate(starts, 1):
            dst = tmpdir / f"clip_{i}.mkv"
            while True:
                cmd = build_cmd(src_path, dst, predict_sample_opts(opts, start, clip_sec), probe, hw=use_hw)
                job["cmd"] = " ".join(cmd)
                job["progress"] = 0
                outcome = run_ffmpeg_watchdog(cmd, job, clip_sec)
                if outcome != "ok" and "-hwaccel" in cmd and outcome != "cancelled":
                    job["log"].append("Decodifica su GPU non riuscita: riprovo questo spezzone in software.")
                    dst.unlink(missing_ok=True)
                    use_hw = False
                    continue
                break
            if outcome == "cancelled":
                job["status"] = "cancelled"
                return
            if outcome != "ok" or not dst.exists():
                job["log"].append(f"Spezzone {i} non riuscito.")
                job["status"] = "error"
                return
            real = float(ffprobe_json(dst).get("format", {}).get("duration") or 0) or clip_sec
            bit_s = real_video_bitrate(dst, real)
            dst.unlink(missing_ok=True)
            if not bit_s:
                job["log"].append(f"Spezzone {i}: bitrate non calcolabile.")
                job["status"] = "error"
                return
            pred["samples"].append({"start": round(start, 1), "kbps": round(bit_s / 1000, 1)})
            pred["done"] = i
        duration = duration / film_speed(opts) if duration else duration
        res = summarize_bitrates([s["kbps"] for s in pred["samples"]], duration)
        pred["result"] = {k: round(v, 1) for k, v in res.items()}
        pred["result"]["duration"] = duration
        job["progress"] = 100
        job["status"] = "done"  # last: the poll must not see "done" before the result is set
    except Exception as e:
        job["status"] = "error"
        job["log"].append(str(e))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return send_from_directory("static", "index.html")


# ---------------------------------------------------------------------------
# Version and "new version available"
# ---------------------------------------------------------------------------
# The commit this image was built from is passed as a build argument (see Dockerfile and deploy.sh).
# The latest commit of main is asked to GitHub at most once an hour, in a background thread, and a
# failure (offline, rate limit) just means "no information": it never breaks the page.
REPO = "milanone/mediaforge-web"
APP_COMMIT = os.environ.get("MEDIAFORGE_COMMIT", "unknown")
APP_COMMIT_DATE = os.environ.get("MEDIAFORGE_COMMIT_DATE", "")
LATEST_TTL = 3600       # seconds between checks when the last one worked
LATEST_RETRY = 600      # ... and after a failure
_latest = {"checked": 0.0, "ok": False, "data": None, "running": False}

# In-page update without giving the container any power over Docker: the page only drops a request file in a
# folder shared with the host; a script run by cron on the host (update-watcher.sh) sees it and runs deploy.sh.
# The watcher touches "alive" every minute, so the page offers the button only when somebody is listening.
UPDATES_DIR = Path(os.environ.get("MEDIAFORGE_UPDATES", "/data/updates"))
WATCHER_MAX_AGE = 150   # seconds without a heartbeat before the watcher is considered gone


def fetch_latest():
    """Latest commit of main on GitHub as {"commit", "date", "message"}; raises on any error."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{REPO}/commits/main",
        headers={"User-Agent": "mediaforge-web", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=5) as r:
        d = json.loads(r.read().decode("utf-8"))
    return {"commit": d["sha"], "date": d["commit"]["committer"]["date"],
            "message": d["commit"]["message"].splitlines()[0]}


def _refresh_latest():
    try:
        _latest["data"] = fetch_latest()
        _latest["ok"] = True
    except Exception:
        _latest["ok"] = False
    finally:
        _latest["checked"] = time.time()
        _latest["running"] = False


def latest_version():
    """Cached latest commit (or None); starts a refresh in the background when the cache is old."""
    ttl = LATEST_TTL if _latest["ok"] else LATEST_RETRY
    if time.time() - _latest["checked"] > ttl and not _latest["running"]:
        _latest["running"] = True
        threading.Thread(target=_refresh_latest, daemon=True).start()
    return _latest["data"]


def updater_available() -> bool:
    """True if the host-side watcher is alive (fresh heartbeat file)."""
    try:
        return time.time() - (UPDATES_DIR / "alive").stat().st_mtime < WATCHER_MAX_AGE
    except OSError:
        return False


def version_payload(latest):
    known = APP_COMMIT not in ("", "unknown")
    status = ""
    try:
        status = (UPDATES_DIR / "status").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return {
        "commit": APP_COMMIT, "short": APP_COMMIT[:7], "date": APP_COMMIT_DATE,
        "latest": latest,
        # only when this build's commit is known: a dev run must not claim to be outdated
        "update_available": bool(known and latest and latest["commit"] != APP_COMMIT),
        "checked": bool(latest),  # False = GitHub has not answered yet (or at all)
        "updater_available": updater_available(),
        "update_status": status,
    }


@app.route("/api/version")
def version():
    return jsonify(version_payload(latest_version()))


@app.route("/api/version/check", methods=["POST"])
def version_check():
    """"Check for updates" button: ask GitHub now (not the hourly cache), wait for the answer."""
    try:
        _latest["data"] = fetch_latest()
        _latest["ok"] = True
        error = None
    except Exception as e:
        _latest["ok"] = False
        error = str(e) or e.__class__.__name__
    _latest["checked"] = time.time()
    payload = version_payload(_latest["data"])
    payload["error"] = error
    return jsonify(payload)


@app.route("/api/update", methods=["POST"])
def update_request():
    """"Update now" button: leave a request for the host watcher (it runs deploy.sh, which pulls and rebuilds)."""
    if not updater_available():
        return jsonify({"error": "l'aggiornamento dalla pagina non e' attivo su questo server"}), 409
    if any(j["status"] == "running" for j in jobs.values()):
        return jsonify({"error": "c'e' una conversione in corso: aspetta che finisca"}), 409
    (UPDATES_DIR / "request").write_text(str(int(time.time())), encoding="utf-8")
    return jsonify({"ok": True})


@app.route("/api/info")
def info():
    return jsonify({"encoders": AVAILABLE_ENCODERS, "presets": PRESETS,
                     "audio_default_bitrate": AUDIO_DEFAULT_BITRATE})


@app.route("/api/browse")
def browse():
    rel = request.args.get("path", "")
    target = (LIBRARY_DIR / rel).resolve()
    if not str(target).startswith(str(LIBRARY_DIR.resolve())):
        abort(403)
    if not target.exists():
        return jsonify({"dirs": [], "files": [], "current": rel})
    dirs, files, entries = [], [], []
    for entry in sorted(target.iterdir(), key=lambda p: p.name.lower()):
        entry_rel = str(entry.relative_to(LIBRARY_DIR))
        if rel == "" and entry.name == "output" and entry.is_dir():
            continue  # cartella di output dell'app stessa, non e una sorgente da convertire
        if entry.is_dir():
            dirs.append(entry_rel)
            entries.append({"name": entry.name, "path": entry_rel, "dir": True,
                            "type": "Cartella", "size": None})
        elif entry.suffix.lower() in VIDEO_EXT:
            files.append(entry_rel)
            try:
                size = entry.stat().st_size
            except OSError:
                size = None
            entries.append({"name": entry.name, "path": entry_rel, "dir": False,
                            "type": entry.suffix.lower().lstrip(".").upper(), "size": size})
    return jsonify({"dirs": dirs, "files": files, "entries": entries, "current": rel})


@app.route("/api/upload", methods=["POST"])
def upload():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"error": "no file"}), 400
    import os
    safe_name = f"{uuid.uuid4().hex}_{os.path.basename(f.filename)}"
    dest = UPLOAD_DIR / safe_name
    f.save(dest)
    return jsonify({"path": safe_name, "source": "upload"})


@app.route("/api/probe")
def probe_route():
    source_type = request.args.get("source", "library")
    rel_path = request.args.get("path", "")
    src = resolve_bin_path(rel_path, source_type)
    if not src.exists():
        return jsonify({"error": "file not found"}), 404

    probe = ffprobe_json(src)
    video, audio, subs, duration = simplify_streams(probe)
    real_bitrate = real_video_bitrate(src, duration)

    def lang_of(s):
        return (s.get("tags", {}) or {}).get("language", "?")

    return jsonify({
        "duration": duration,
        "size": src.stat().st_size,
        "video": {
            "codec": video.get("codec_name") if video else None,
            "width": video.get("width") if video else None,
            "height": video.get("height") if video else None,
            "fps": eval(video["r_frame_rate"]) if video and "/" in str(video.get("r_frame_rate", "")) else None,
            "real_bitrate": real_bitrate,
            "declared_bitrate": declared_video_bitrate(video),
            "sar": video.get("sample_aspect_ratio") if video else None,
            "dar": video.get("display_aspect_ratio") if video else None,
            "non_square": bool(video and non_square_pixels(video)),
        } if video else None,
        "audio": [
            {"index": i, "codec": s.get("codec_name"), "language": lang_of(s),
             "channels": s.get("channels"), "title": (s.get("tags", {}) or {}).get("title", "")}
            for i, s in enumerate(audio)
        ],
        "subtitles": [
            {"index": i, "codec": s.get("codec_name"), "language": lang_of(s)}
            for i, s in enumerate(subs)
        ],
    })


STD_RATES = [(24000/1001, "24000/1001"), (24.0, "24"), (25.0, "25"), (30000/1001, "30000/1001"),
             (30.0, "30"), (50.0, "50"), (60000/1001, "60000/1001"), (60.0, "60")]


def parse_rate(text):
    try:
        a, b = str(text).split("/")
        return float(a) / float(b) if float(b) else None
    except (ValueError, AttributeError):
        return None


def fps_ratio_regular(declared, real):
    """True when the declared rate is a whole multiple (2x, 3x...) of the real one: the repeats then come in regular runs
    (A A B B) and dropping them with the fps filter keeps every real frame (tried with 7 phases of the pairs, 50 -> 25).
    At any other ratio (30 for 24: one repeat every 5 frames, in a pattern that changes from file to file) fps= can take a
    repeat and skip a good frame (tried: up to 25% of the real frames lost; decimate still lost up to 8%), while keeping
    the repeats costs about 8% in size: the rate is left alone. Same rule as the desktop (rapporto_fps_regolare)."""
    if not real:
        return False
    r = declared / real
    return round(r) >= 2 and abs(r - round(r)) <= 0.03


_fps_cache = {}   # (path, mtime, size) -> answer: the page asks by itself when a file is selected, measure once


@app.route("/api/detect_fps")
def detect_fps():
    """Stima i fotogrammi realmente distinti (senza ripetizioni) su alcuni spezzoni."""
    src = resolve_bin_path(request.args.get("path", ""), request.args.get("source", "library"))
    if not src.exists():
        return jsonify({"error": "file not found"}), 404
    st = src.stat()
    cache_key = (str(src), st.st_mtime_ns, st.st_size)
    if cache_key in _fps_cache:
        return jsonify(_fps_cache[cache_key])
    probe = ffprobe_json(src)
    video = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), None)
    if not video:
        return jsonify({"error": "nessun flusso video"}), 400
    declared = parse_rate(video.get("avg_frame_rate")) or parse_rate(video.get("r_frame_rate"))
    duration = float(probe.get("format", {}).get("duration") or 0)
    win = 8.0
    if not declared or duration < win * 2:
        return jsonify({"error": "file troppo corto o fps non rilevabile"}), 400
    points = [duration * f for f in (0.15, 0.3, 0.5, 0.7, 0.85)]
    values = []
    deadline = time.time() + 150
    for t in points:
        if time.time() > deadline:
            break
        t = min(t, duration - win - 1)
        r = subprocess.run(
            [FFMPEG, "-hide_banner", "-nostats", "-ss", f"{t:.1f}", "-t", str(win), "-i", str(src),
             "-map", "0:v:0", "-an", "-sn", "-vf", "scale=320:-2,mpdecimate,showinfo", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        n = len(re.findall(r"Parsed_showinfo.*\bn:\s*\d+", r.stderr))
        if n:
            values.append(n / win)
    if not values:
        return jsonify({"error": "analisi non riuscita"}), 500
    values.sort()
    # le scene quasi ferme fanno scartare fotogrammi veri: il massimo e' la stima migliore
    effective = values[-1]
    match = min(STD_RATES, key=lambda x: abs(x[0] - effective))
    suggestion = match[1] if abs(match[0] - effective) / match[0] <= 0.04 else None
    ntsc = abs(declared * 1.001 - round(declared * 1.001)) < 0.01
    if suggestion and ntsc and suggestion in ("24", "30", "60"):
        suggestion = {"24": "24000/1001", "30": "30000/1001", "60": "60000/1001"}[suggestion]
    no_dups = effective >= declared * 0.93
    answer = {
        "declared": declared, "effective": round(effective, 2),
        "per_window": [round(v, 2) for v in values],
        "duplicates_pct": 0 if no_dups else round((1 - effective / declared) * 100),
        "suggestion": "" if no_dups else suggestion,
        "irregular": (not no_dups) and suggestion is None,
        # repeats in a whole ratio (60 for 30) can be dropped safely; any other (30 for 24) is left alone
        "regular": (not no_dups) and suggestion is not None and fps_ratio_regular(declared, match[0]),
    }
    if len(_fps_cache) >= 50:
        _fps_cache.pop(next(iter(_fps_cache)))
    _fps_cache[cache_key] = answer
    return jsonify(answer)


@app.route("/api/preview", methods=["POST"])
def preview():
    data = request.get_json(force=True)
    src = resolve_bin_path(data.get("path", ""), data.get("source", "library"))
    if not src.exists():
        return jsonify({"error": "file not found"}), 404
    probe = ffprobe_json(src)
    dst = OUTPUT_DIR / ("preview" + container_ext(data, src))
    cmd = build_cmd(src, dst, data, probe)
    video, _, _, _ = simplify_streams(probe)
    speed_warning = film_speed_warning(data, video)
    return jsonify({"cmd": " ".join(cmd), "warnings": ar_warnings(data, video) + ([speed_warning] if speed_warning else [])})


@app.route("/api/frame_preview", methods=["POST"])
def frame_preview():
    """Estrae UN fotogramma applicando la stessa catena di filtri (-vf) che
    verrebbe usata nella conversione reale (scale/DAR/flip), cosi l'anteprima
    coincide sempre con l'output vero - stessa logica di costruisci_filtri_video
    in MediaForge desktop, condivisa tra comando reale e frame di anteprima."""
    data = request.get_json(force=True)
    if data.get("mode") in ("fix_hvc1", "fix_bitrate") or data.get("audio_only"):
        abort(404)
    src = resolve_bin_path(data.get("path", ""), data.get("source", "library"))
    if not src.exists():
        return jsonify({"error": "file not found"}), 404

    probe = ffprobe_json(src)
    video, _, _, duration = simplify_streams(probe)
    if not video:
        return jsonify({"error": "nessuno stream video"}), 400

    try:
        ts = float(data["start"]) if data.get("start") else (duration or 10) / 3
    except (TypeError, ValueError):
        ts = (duration or 10) / 3

    filters = build_filters(data, video, bake_ar=True)
    cmd = [FFMPEG, "-y", "-ss", str(ts), "-i", str(src)]
    if filters:
        cmd += ["-vf", ",".join(filters)]
    cmd += ["-frames:v", "1", "-q:v", "3", "-f", "image2", "-c:v", "mjpeg", "pipe:1"]

    try:
        r = subprocess.run(cmd, capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
        if r.returncode != 0 or not r.stdout:
            return jsonify({"error": "impossibile estrarre il fotogramma"}), 500
        return Response(r.stdout, mimetype="image/jpeg")
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def unique_output_name(stem: str, suffix: str, directory: Path = None) -> str:
    """Nome file pulito (senza prefissi tecnici tipo l'id del job) nella cartella
    di destinazione (di norma quella del sorgente): se esiste gia un file con quel
    nome, aggiunge (1), (2)... invece di sovrascrivere una conversione precedente."""
    directory = directory or OUTPUT_DIR
    candidate = f"{stem}{suffix}"
    if not (directory / candidate).exists():
        return candidate
    n = 1
    while (directory / f"{stem} ({n}){suffix}").exists():
        n += 1
    return f"{stem} ({n}){suffix}"


def container_ext(opts, src: Path = None):
    if opts.get("mode") in ("fix_hvc1", "fix_bitrate"):
        return src.suffix if src else ".mp4"
    if opts.get("audio_only"):
        return AUDIO_ONLY_EXT.get(opts.get("audio_mode", "aac"), ".mka")
    return ".mp4" if opts.get("container") == "mp4" else ".mkv"


@app.route("/api/stream")
def stream():
    """Serve il file sorgente (libreria o upload) per la riproduzione inline
    nel browser (<video>), non come download forzato - a differenza di
    /api/download supporta le richieste Range necessarie per il seek."""
    source_type = request.args.get("source", "library")
    rel_path = request.args.get("path", "")
    src = resolve_bin_path(rel_path, source_type)
    if not src.exists():
        abort(404)
    return send_from_directory(src.parent, src.name, as_attachment=False, conditional=True)


@app.route("/api/play/<job_id>")
def play(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        abort(404)
    dst = Path(job["dst"])
    return send_from_directory(dst.parent, dst.name, as_attachment=False, conditional=True)


SUBS_MODE_LABELS = {"copy": "Copia", "srt": "Converti in SRT", "no": "Escludi", "mux": "Muxa a fine codifica"}


def describe_job(data, probe, src_path, out_name):
    """[label, value] pairs that say what a job does, in the words of the options page: shown while it runs (the page
    hides the options then) and again to whoever opens the page during the encode."""
    video, _audio, source_subs, _dur = simplify_streams(probe)
    src = src_path.name
    if video:
        src += f" ({video.get('codec_name')} {video.get('width')}x{video.get('height')})"
    rows = [["Sorgente", src], ["Uscita", out_name]]
    mode = data.get("mode")
    if mode == "fix_hvc1":
        return rows + [["Operazione", "Correzione del tag HEVC (hvc1): remux, nessuna ricodifica"]]
    if mode == "fix_bitrate":
        return rows + [["Operazione", "Correzione del tag bitrate con il valore reale: remux, nessuna ricodifica"]]

    def audio_rows():
        am = data.get("audio_mode", "copy")
        if am in AUDIO_DEFAULT_BITRATE:
            try:
                kbps = int(data.get("audio_bitrate") or AUDIO_DEFAULT_BITRATE[am])
            except (TypeError, ValueError):
                kbps = AUDIO_DEFAULT_BITRATE[am]
            what = f"{am.upper()} {kbps} kb/s"
        else:
            what = ("Re-encoded (film speed), codec and bitrate of the source" if film_speed(data) != 1.0
                    else "Copia originale")
        idx = data.get("audio_indices")
        return [["Audio", what + ("" if idx is None else f" ({len(idx)} tracce scelte)")]]

    if data.get("audio_only"):
        return rows + [["Operazione", "Solo audio"]] + audio_rows()
    codec = data.get("codec", "hevc_qsv")
    rows.append(["Codec video", next((e["label"] for e in AVAILABLE_ENCODERS if e["value"] == codec), codec)])
    if codec != COPY_VIDEO:
        try:
            kbps = int(data.get("bitrate_kbps") or 0)
        except (TypeError, ValueError):
            kbps = 0
        rows.append(["Controllo", f"Bitrate medio {kbps} kb/s" + (" · 2 passate" if data.get("two_pass") else "")
                     if kbps else f"Qualità costante, CRF {data.get('quality')}"])
        if data.get("preset"):
            rows.append(["Preset", str(data["preset"])])
        if data.get("look_ahead") and codec.endswith("_qsv"):      # the option exists only for the QSV encoders
            rows.append(["Look-ahead", "sì"])
        if data.get("resolution_cap"):
            rows.append(["Risoluzione massima", f"{data['resolution_cap']}p"])
        if data.get("fps"):
            rows.append(["FPS", str(data["fps"])])
        if deinterlace_mode(data):
            rows.append(["Deinterlace", "double frame rate" if data["deinterlace"] == "field" else "same frame rate"])
        if data.get("flip"):
            rows.append(["Capovolgi", str(data["flip"])])
        if film_speed(data) != 1.0:
            rows.append(["Film speed", f"{data['speed']}" + ("" if data.get("keep_pitch", True) else ", pitch follows")])
        if data.get("ar_mode") and data["ar_mode"] != "none":
            rows.append(["Aspect ratio", f"{data['ar_mode']} {data.get('ar_ratio') or ''}".strip()])
    rows += audio_rows()
    sub_idx = data.get("sub_indices")
    if source_subs:                      # nothing to say about subtitles for a file that has none
        rows.append(["Sottotitoli", SUBS_MODE_LABELS.get(data.get("subs_mode", "copy"), "Copia")
                     + ("" if sub_idx is None else f" ({len(sub_idx)} tracce scelte)")])
    if data.get("start") or data.get("duration"):
        rows.append(["Taglio", f"da {data.get('start') or '0:00:00'}" + (f", durata {data['duration']}" if data.get("duration") else "")])
    rows.append(["Contenitore", container_ext(data, src_path).lstrip(".")])
    return rows


@app.route("/api/encode", methods=["POST"])
def encode():
    data = request.get_json(force=True)
    source_type = data.get("source", "library")
    rel_path = data.get("path", "")
    src_path = resolve_bin_path(rel_path, source_type)
    if not src_path.exists():
        return jsonify({"error": "file not found"}), 404

    probe = ffprobe_json(src_path)

    if data.get("mode") == "fix_hvc1":
        video, _, _, _ = simplify_streams(probe)
        if not video or video.get("codec_name") != "hevc":
            return jsonify({"error": "Il file sorgente non è HEVC: il tag hvc1 non è applicabile."}), 400

    # Se la cartella di output e' stata rimossa da fuori (es. pulizia manuale
    # sul mount host), ricrearla al volo invece di far fallire l'encode.
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    job_id = uuid.uuid4().hex
    suffix = container_ext(data, src_path)
    mode = data.get("mode")
    if mode == "fix_hvc1":
        codec_tag = "hvc1fix"
    elif mode == "fix_bitrate":
        codec_tag = "bitratefix"
    elif data.get("audio_only"):
        codec_tag = "audio"
    else:
        codec_tag = data.get("codec", "hevc_qsv").replace("_qsv", "")
    # Output accanto al sorgente (suffisso nel nome, mai sovrascrive); per i file
    # caricati dal browser (cartella uploads) resta la cartella di output dedicata.
    out_dir = src_path.parent if source_type == "library" else OUTPUT_DIR
    out_name = unique_output_name(f"{src_path.stem}-{codec_tag}", suffix, out_dir)
    dst_path = out_dir / out_name

    jobs[job_id] = {
        "status": "running", "progress": 0, "log": [],
        "src": str(src_path), "out_name": out_name, "dst": str(dst_path),
        "output_bitrate": None, "output_size": None, "started_at": time.time(),
        "audio_kbps": audio_output_kbps(data, probe),   # set from the start so the page does not flicker
        "params": describe_job(data, probe, src_path, out_name),
    }

    t = threading.Thread(target=run_encode, args=(job_id, src_path, dst_path, data, probe), daemon=True)
    t.start()
    return jsonify({"job_id": job_id, "params": jobs[job_id]["params"]})


@app.route("/api/predict", methods=["POST"])
def predict():
    """"Predict bitrate": encodes a few short clips with the current settings and returns a job to poll
    (/api/status/<id>, "predict" key) and to cancel (/api/stop/<id>). Body: the usual options plus
    n (clips), clip_min (length in minutes) and times (typed start times, empty = random)."""
    data = request.get_json(force=True)
    src_path = resolve_bin_path(data.get("path", ""), data.get("source", "library"))
    if not src_path.exists():
        return jsonify({"error": "file not found"}), 404
    if data.get("audio_only") or data.get("bitrate_kbps") or data.get("codec") == COPY_VIDEO:
        return jsonify({"error": "Funziona con il video in modalita' qualita' costante (CRF)."}), 400
    probe = ffprobe_json(src_path)
    video, _, _, duration = simplify_streams(probe)
    if not video or not duration:
        return jsonify({"error": "nessun flusso video o durata non leggibile"}), 400
    try:
        n = int(data.get("n", PREDICT_DEFAULT_CLIPS))
        clip_sec = float(data.get("clip_min", PREDICT_DEFAULT_CLIP_MIN)) * 60
        if not 1 <= n <= PREDICT_MAX_CLIPS or clip_sec <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": f"Spezzoni: da 1 a {PREDICT_MAX_CLIPS}, durata: minuti maggiori di 0."}), 400
    clip_sec = min(clip_sec, duration)
    times = str(data.get("times") or "").strip()
    try:
        starts = parse_start_times(times, duration, clip_sec) if times else predict_start_times(duration, n, clip_sec)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    job_id = uuid.uuid4().hex
    jobs[job_id] = {
        "status": "running", "progress": 0, "log": [], "kind": "predict",
        "src": str(src_path), "out_name": "", "dst": "", "output_bitrate": None, "output_size": None,
        "started_at": time.time(),
        "predict": {"n": len(starts), "done": 0, "clip_sec": clip_sec, "starts": [round(s, 1) for s in starts],
                    "samples": [], "result": None},
    }
    threading.Thread(target=run_predict, args=(job_id, src_path, data, probe, starts, clip_sec),
                     daemon=True).start()
    return jsonify({"job_id": job_id, "starts": [round(s, 1) for s in starts]})


@app.route("/api/predict_points")
def predict_points():
    """New random clip start times for "Predict bitrate" (the page's "Nuovi punti" button): same rule as the
    random mode of /api/predict (predict_start_times), returned in seconds so the page can show them."""
    src_path = resolve_bin_path(request.args.get("path", ""), request.args.get("source", "library"))
    if not src_path.exists():
        return jsonify({"error": "file not found"}), 404
    _, _, _, duration = simplify_streams(ffprobe_json(src_path))
    try:
        n = int(request.args.get("n", PREDICT_DEFAULT_CLIPS))
        clip_sec = float(request.args.get("clip_min", PREDICT_DEFAULT_CLIP_MIN)) * 60
        if not duration or not 1 <= n <= PREDICT_MAX_CLIPS or clip_sec <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({"error": f"Spezzoni: da 1 a {PREDICT_MAX_CLIPS}, durata: minuti maggiori di 0."}), 400
    return jsonify({"starts": [round(s, 1) for s in predict_start_times(duration, n, min(clip_sec, duration))]})


@app.route("/api/jobs")
def list_jobs():
    """Lavori in corso (per riagganciare la pagina dopo una chiusura o da un altro PC)."""
    return jsonify([{"job_id": jid, "src": Path(j["src"]).name, "out_name": j["out_name"],
                     "progress": j["progress"], "params": j.get("params")}
                    for jid, j in jobs.items() if j["status"] == "running" and j.get("kind") != "predict"])


@app.route("/api/status/<job_id>")
def status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify({
        "status": job["status"],
        "progress": job["progress"],
        "log": job["log"][-50:],
        "output_bitrate": job.get("output_bitrate"),
        "output_size": job.get("output_size"),
        "partial": bool(job.get("partial")),
        "gpu_warning": bool(job.get("gpu_warning")),
        "duration": job.get("duration"),
        "stats": job.get("stats"),
        "predict": job.get("predict"),
        "params": job.get("params"),
        "audio_kbps": job.get("audio_kbps"),   # subtracted in the bitrate chart; None = unknown (chart includes audio)
        # only the samples the page does not have yet (?h=<how many it has>)
        "history": job.get("history", [])[request.args.get("h", 0, type=int):],
        "history_total": len(job.get("history", [])),
    })


@app.route("/api/bitrate_chart/<job_id>")
def bitrate_chart(job_id):
    """Exact video bitrate per interval of a finished job (?step=60, ?source=1 adds the source, ?csv=1 downloads)."""
    job = jobs.get(job_id)
    if not job or job.get("kind") == "predict":
        return jsonify({"error": "not found"}), 404
    if job["status"] != "done":
        return jsonify({"error": "la conversione non e' finita"}), 400
    saver = job.get("_csv_thread")
    if saver is not None:
        saver.join(timeout=900)     # it reads the same packets: wait, then use its cache, and know if the CSV is saved
    step = request.args.get("step", 60, type=int)
    if not 2 <= step <= 3600:
        step = 60
    with_source = request.args.get("source") == "1"
    try:
        rows = bitrate_chart_rows(job, step, with_source)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if request.args.get("csv") == "1":
        name = Path(job["dst"]).stem + "_bitrate.csv"
        return Response(bitrate_csv_text(rows, with_source), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}"'})
    return jsonify({"step": step, "saved_csv": bool(job.get("bitrate_csv")), "csv_path": job.get("bitrate_csv_path"),
                    "points": [{"start": s, "end": e, "kbps": k, "source_kbps": sk} for s, e, k, sk in rows]})


@app.route("/api/file_bitrate_chart")
def file_bitrate_chart():
    """Same chart for any video file of the library or the uploads, no job needed (it keeps working after a restart
    of the server, which forgets the jobs). ?source=library|upload&path=..&step=60[&csv=1]."""
    path = resolve_bin_path(request.args.get("path", ""), request.args.get("source", "library"))
    if not path.is_file():
        return jsonify({"error": "file not found"}), 404
    step = request.args.get("step", 60, type=int)
    if not 2 <= step <= 3600:
        step = 60
    try:
        rows = bitrate_chart_rows(file_bitrate_job(path), step)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if request.args.get("csv") == "1":
        return Response(bitrate_csv_text(rows), mimetype="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{path.stem}_bitrate.csv"'})
    saved = path.with_name(path.stem + "_bitrate.csv")
    return jsonify({"step": step, "saved_csv": saved.exists(), "csv_path": display_path(saved) if saved.exists() else None,
                    "points": [{"start": s, "end": e, "kbps": k, "source_kbps": None} for s, e, k, _sk in rows]})


@app.route("/api/stop/<job_id>", methods=["POST"])
def stop_job(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    proc = job.get("proc")
    if not proc or job["status"] != "running":
        return jsonify({"error": "il job non e' in esecuzione"}), 400

    job["cancel_requested"] = True
    try:
        proc.terminate()
    except Exception:
        pass

    def _escalate():
        time.sleep(5)
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass

    threading.Thread(target=_escalate, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/finish/<job_id>", methods=["POST"])
def finish_job(job_id):
    """Clean stop that keeps the partial output (see run_ffmpeg_watchdog, "finished")."""
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    if not job.get("proc") or job["status"] != "running":
        return jsonify({"error": "il job non e' in esecuzione"}), 400
    job["finish_requested"] = True
    return jsonify({"ok": True})


@app.route("/api/retry_software/<job_id>", methods=["POST"])
def retry_software(job_id):
    """After the GPU decoder warning: stop this attempt and redo the whole job with software decoding."""
    job = jobs.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    if job["status"] != "running" or not job.get("gpu_warning"):
        return jsonify({"error": "nessun avviso del decoder GPU su questo lavoro"}), 400
    job["retry_software"] = True
    return jsonify({"ok": True})


@app.route("/api/download/<job_id>")
def download(job_id):
    job = jobs.get(job_id)
    if not job or job["status"] != "done":
        abort(404)
    dst = Path(job["dst"])
    return send_from_directory(dst.parent, dst.name, as_attachment=True, download_name=job["out_name"])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5050)
