#!/usr/bin/env python3
"""
MiniCode media: аудио и видео.

Что умеет:
  * probe()          - длительность, кодеки, разрешение, дорожки (ffprobe, запасной путь: ffmpeg -i и wave);
  * extract_frames() - N кадров, равномерно по видео или внутри отрезка (ffmpeg), JPEG, уже уменьшенные;
  * extract_audio()  - дорожка в WAV 16 кГц моно (для распознавания речи или передачи модели);
  * transcribe()     - речь в текст с метками времени: faster-whisper, иначе openai-whisper.

ffmpeg берётся из PATH или из пакета imageio-ffmpeg (pip install imageio-ffmpeg: бинарник внутри пакета).
Распознавание речи - необязательная зависимость: pip install faster-whisper.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".avi", ".webm", ".flv", ".wmv", ".m4v", ".mpg", ".mpeg", ".ts", ".3gp", ".ogv"}
AUDIO_EXT = {".mp3", ".wav", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".wma", ".amr", ".aiff", ".aif", ".mka"}

_NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}  # не мигать консолью на Windows


class MediaError(Exception):
    pass


def fmt_time(sec):
    sec = max(0, float(sec or 0))
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def parse_time(v, default=None):
    """'90', '1:30', '01:02:03', '1m30s' -> секунды."""
    if v is None or str(v).strip() == "":
        return default
    t = str(v).strip().lower().replace(",", ".")
    if re.fullmatch(r"\d+(\.\d+)?", t):
        return float(t)
    if ":" in t:
        parts = [float(x) for x in t.split(":")]
        sec = 0.0
        for p in parts:
            sec = sec * 60 + p
        return sec
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?", t)
    if m and any(m.groups()):
        return int(m.group(1) or 0) * 3600 + int(m.group(2) or 0) * 60 + float(m.group(3) or 0)
    raise MediaError(f"bad time value '{v}' (use seconds, mm:ss or hh:mm:ss)")


# --------------------------------------------------------------------------- #
# Инструменты
# --------------------------------------------------------------------------- #
_cache = {}


def find_ffmpeg():
    if "ffmpeg" not in _cache:
        exe = shutil.which("ffmpeg")
        if not exe:
            try:
                import imageio_ffmpeg  # type: ignore
                exe = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                exe = None
        _cache["ffmpeg"] = exe
    return _cache["ffmpeg"]


def find_ffprobe():
    if "ffprobe" not in _cache:
        _cache["ffprobe"] = shutil.which("ffprobe")
    return _cache["ffprobe"]


def whisper_engine():
    """'faster-whisper' | 'whisper' | None."""
    if "whisper" not in _cache:
        eng = None
        for mod, name in (("faster_whisper", "faster-whisper"), ("whisper", "whisper")):
            try:
                __import__(mod)
                if mod == "whisper" and not hasattr(__import__("whisper"), "load_model"):
                    continue
                eng = name
                break
            except Exception:
                continue
        _cache["whisper"] = eng
    return _cache["whisper"]


def capabilities():
    """Что доступно на этой машине (для баннера и /doctor)."""
    try:
        from PIL import Image  # noqa: F401
        pil = True
    except Exception:
        pil = False
    return {"ffmpeg": bool(find_ffmpeg()), "ffprobe": bool(find_ffprobe()), "whisper": whisper_engine(), "pillow": pil}


def _run(cmd, timeout=120, binary=False):
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, **_NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise MediaError(f"{Path(cmd[0]).name} timed out after {timeout}s")
    except OSError as e:
        raise MediaError(f"cannot run {cmd[0]}: {e}")
    return p


# --------------------------------------------------------------------------- #
# probe
# --------------------------------------------------------------------------- #
def probe(path):
    """-> dict(duration, size, format, streams=[{type, codec, width, height, fps, channels, rate, bitrate, lang}])."""
    path = str(path)
    info = {"duration": None, "size": os.path.getsize(path), "format": "", "streams": []}
    fp = find_ffprobe()
    if fp:
        p = _run([fp, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path], 30)
        if p.returncode == 0:
            try:
                d = json.loads(p.stdout.decode("utf-8", "replace"))
                fmt = d.get("format", {})
                info["duration"] = float(fmt["duration"]) if fmt.get("duration") not in (None, "N/A") else None
                info["format"] = fmt.get("format_long_name") or fmt.get("format_name", "")
                for s in d.get("streams", []):
                    fps = None
                    m = re.fullmatch(r"(\d+)/(\d+)", s.get("avg_frame_rate", "") or "")
                    if m and int(m.group(2)):
                        fps = int(m.group(1)) / int(m.group(2))
                    st = {"type": s.get("codec_type"), "codec": s.get("codec_name"), "width": s.get("width"),
                          "height": s.get("height"), "fps": round(fps, 2) if fps else None,
                          "channels": s.get("channels"), "rate": s.get("sample_rate"),
                          "bitrate": s.get("bit_rate"), "lang": (s.get("tags") or {}).get("language")}
                    if s.get("codec_type") == "video" and (s.get("disposition") or {}).get("attached_pic"):
                        st["cover"] = True
                    info["streams"].append(st)
                    if info["duration"] is None and s.get("duration") not in (None, "N/A"):
                        info["duration"] = float(s["duration"])
                return info
            except (ValueError, KeyError):
                pass
    ff = find_ffmpeg()
    if ff:  # ffmpeg -i печатает сведения в stderr и завершается с ошибкой «нет выхода» - это нормально
        p = _run([ff, "-hide_banner", "-i", path], 30)
        err = p.stderr.decode("utf-8", "replace")
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
        if m:
            info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        for line in err.splitlines():
            m = re.search(r"Stream #\S+?(?:\((\w+)\))?: (Video|Audio): (\w+)(.*)", line)
            if not m:
                continue
            st = {"type": m.group(2).lower(), "codec": m.group(3), "lang": m.group(1)}
            wh = re.search(r"(\d{2,5})x(\d{2,5})", m.group(4))
            if wh:
                st["width"], st["height"] = int(wh.group(1)), int(wh.group(2))
            fps = re.search(r"([\d.]+) fps", m.group(4))
            if fps:
                st["fps"] = float(fps.group(1))
            hz = re.search(r"(\d+) Hz", m.group(4))
            if hz:
                st["rate"] = hz.group(1)
            info["streams"].append(st)
        if info["streams"] or info["duration"]:
            return info
    if str(path).lower().endswith(".wav"):
        try:
            with wave.open(path) as w:
                info["duration"] = w.getnframes() / float(w.getframerate())
                info["streams"].append({"type": "audio", "codec": "pcm", "channels": w.getnchannels(),
                                        "rate": str(w.getframerate())})
                info["format"] = "WAV"
                return info
        except Exception:
            pass
    raise MediaError("cannot read this file as audio/video (install ffmpeg: https://ffmpeg.org or pip install imageio-ffmpeg)")


def describe(info):
    """Короткое текстовое описание для модели."""
    lines = [f"duration: {fmt_time(info['duration'])} ({info['duration']:.1f} s)" if info.get("duration") else "duration: unknown",
             f"container: {info.get('format') or '?'}, size: {info['size'] / 1048576:.1f} MB"]
    for i, s in enumerate(info["streams"]):
        if s["type"] == "video":
            lines.append(f"video #{i}: {s.get('codec')} {s.get('width')}x{s.get('height')}"
                         + (f" {s['fps']} fps" if s.get("fps") else "") + (" (cover art)" if s.get("cover") else ""))
        elif s["type"] == "audio":
            lines.append(f"audio #{i}: {s.get('codec')} {s.get('channels') or '?'} ch {s.get('rate') or '?'} Hz"
                         + (f" lang={s['lang']}" if s.get("lang") and s["lang"] != "und" else ""))
        elif s["type"] == "subtitle":
            lines.append(f"subtitles #{i}: {s.get('codec')}" + (f" lang={s['lang']}" if s.get("lang") else ""))
    return "\n".join(lines)


def has_stream(info, kind):
    return any(s["type"] == kind and not s.get("cover") for s in info["streams"])


# --------------------------------------------------------------------------- #
# Кадры
# --------------------------------------------------------------------------- #
def extract_frames(path, n=8, start=0.0, end=None, max_side=768, duration=None, cancel=None):
    """-> [(секунда, jpeg_bytes)]. Кадры берутся из середин n равных отрезков между start и end."""
    ff = find_ffmpeg()
    if not ff:
        raise MediaError("ffmpeg not found: install it (https://ffmpeg.org) or run: pip install imageio-ffmpeg")
    n = max(1, min(int(n), 32))
    dur = duration
    end = dur if end is None else min(end, dur) if dur else end
    if end is None or end <= start:
        times = [start]
    else:
        seg = (end - start) / n
        times = [start + (i + 0.5) * seg for i in range(n)]
    vf = (f"scale='if(gt(iw,ih),min({max_side},iw),-2)':'if(gt(iw,ih),-2,min({max_side},ih))'")

    def grab(t):
        if cancel is not None and cancel():
            return None
        p = _run([ff, "-v", "error", "-ss", f"{t:.3f}", "-i", str(path), "-frames:v", "1", "-an", "-sn", "-vf", vf,
                  "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "4", "-"], 60)
        return (t, p.stdout) if p.returncode == 0 and len(p.stdout) > 200 else None

    with ThreadPoolExecutor(max_workers=min(4, len(times))) as ex:
        frames = [f for f in ex.map(grab, times) if f]
    if not frames:
        raise MediaError("no frames could be extracted (is this a video file?)")
    return frames


# --------------------------------------------------------------------------- #
# Звук
# --------------------------------------------------------------------------- #
def extract_audio(path, start=0.0, end=None, rate=16000, out=None, cancel=None):
    """-> путь к WAV (моно, rate Гц). Если out не задан, файл временный: удаляйте после использования."""
    ff = find_ffmpeg()
    if not ff:
        if str(path).lower().endswith(".wav") and not start and end is None:
            return str(path)  # WAV можно использовать как есть
        raise MediaError("ffmpeg not found: install it (https://ffmpeg.org) or run: pip install imageio-ffmpeg")
    out = out or tempfile.mkstemp(suffix=".wav", prefix="minicode_")[1]
    cmd = [ff, "-v", "error", "-y"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path)]
    if end is not None:
        cmd += ["-t", f"{max(0.1, end - start):.3f}"]
    cmd += ["-vn", "-sn", "-ac", "1", "-ar", str(rate), "-c:a", "pcm_s16le", out]
    p = _run(cmd, 600)
    if p.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 100:
        try:
            os.unlink(out)
        except OSError:
            pass
        raise MediaError("no audio track could be extracted: " + p.stderr.decode("utf-8", "replace").strip()[-200:])
    return out


# --------------------------------------------------------------------------- #
# Распознавание речи
# --------------------------------------------------------------------------- #
_models = {}
_model_lock = threading.Lock()


def _faster_model(name):
    from faster_whisper import WhisperModel  # type: ignore
    with _model_lock:
        if ("fw", name) not in _models:
            try:
                _models[("fw", name)] = WhisperModel(name, device="auto", compute_type="auto")
            except Exception:
                _models[("fw", name)] = WhisperModel(name, device="cpu", compute_type="int8")
        return _models[("fw", name)]


def transcribe(wav_path, language=None, model="small", cancel=None, offset=0.0, max_chars=60000):
    """-> (текст с метками '[mm:ss] фраза', язык). Метки сдвигаются на offset секунд (начало отрезка)."""
    eng = whisper_engine()
    if not eng:
        raise MediaError("speech recognition is not installed on the client: pip install faster-whisper "
                         "(or openai-whisper). The model downloads once on first use.")
    lang = (language or "").strip().lower() or None
    lines, total = [], 0
    if eng == "faster-whisper":
        m = _faster_model(model)
        segs, info = m.transcribe(str(wav_path), language=lang, vad_filter=True, beam_size=3)
        det = getattr(info, "language", lang)
        for s in segs:
            if cancel is not None and cancel():
                raise MediaError("cancelled")
            t = s.text.strip()
            if t:
                line = f"[{fmt_time(s.start + offset)}] {t}"
                lines.append(line)
                total += len(line)
                if total > max_chars:
                    lines.append("... [transcript cut: ask for a narrower start/end range]")
                    break
        return "\n".join(lines), det
    import whisper  # type: ignore
    with _model_lock:
        if ("ow", model) not in _models:
            _models[("ow", model)] = whisper.load_model(model)
    res = _models[("ow", model)].transcribe(str(wav_path), language=lang, verbose=False)
    for s in res.get("segments", []):
        t = s["text"].strip()
        if t:
            lines.append(f"[{fmt_time(s['start'] + offset)}] {t}")
    return "\n".join(lines)[:max_chars], res.get("language", lang)
