"""Один способ калибровки подложки и сохранения уже проверенного звука при правке картинки."""
import json
import math
import re
import subprocess
from pathlib import Path
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from common import ffmpeg_bin, ffprobe_bin, require_queue
from workflow import identity


def levels(path, duration=None, start=0, fade=0):
    """Один RMS на 50 мс. В память не загружается аудиодорожка целиком."""
    require_queue("калибровка музыкальной подложки")
    filters = ["aresample=8000"]
    if duration:
        filters += [f"atrim=duration={duration}"]
        if fade:
            filters += [f"afade=t=out:st={max(0,duration-fade)}:d={fade}"]
    filters += ["asetnsamples=n=400:p=0", "astats=metadata=1:reset=1",
                "ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-"]
    p = subprocess.run([ffmpeg_bin(), "-v", "error", "-ss", str(start), "-i", str(path),
                        "-vn", "-ac", "1", "-ar", "8000", "-af", ",".join(filters),
                        "-f", "null", "-"], capture_output=True, encoding="utf-8", errors="replace")
    if p.returncode:
        raise ValueError(f"Не замерить звук {Path(path).name}: {p.stderr[-300:]}")
    return [max(-120, float(v)) for v in re.findall(r"RMS_level=([-\w.]+)", p.stdout)]


def calibrate(speech, music, duration, target=-22, start=0, fade=1.5):
    import numpy as np
    if not -26.5 <= target <= -12:
        raise ValueError("Подложка должна быть от −26.5 до −12 дБ от речи")
    s, m = levels(speech), levels(music, duration, start, fade)
    if len(m) < len(s)-2:
        raise ValueError("Музыкальный материал короче дубля; сначала подобрать нужное окно")
    n = min(len(s), len(m))
    s, m = np.array(s[:n]), np.array(m[:n])
    active = s > np.percentile(s, 60)
    if not active.any():
        raise ValueError("Нет речи для калибровки музыки")
    quiet = s < np.median(s[active])-30
    if quiet.sum() < 40:
        raise ValueError("Для автоматического баланса нужно ≥2 секунд настоящих пауз; задать уровни после прослушивания")
    sp, mp = 10**(s/10), 10**(m/10)
    lo, hi = 0, 8
    for _ in range(44):
        gain = (lo+hi)/2
        mixed = 10*np.log10(sp+mp*gain*gain+1e-24)
        under = float(np.median(mixed[quiet])-np.median(mixed[active]))
        if under < target:
            lo = gain
        else:
            hi = gain
    if abs(under-target)>.2:
        raise ValueError("Нужный баланс музыки недостижим на этом материале")
    return {"gain": gain, "predicted_db": under, "quiet_seconds": float(quiet.sum()*.05)}


def signature(page, project):
    """Только слышимые дорожки и их настройки; замена B-roll/титров не меняет подпись."""
    class Media(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.tags=[]
        def handle_starttag(self, tag, attrs):
            if tag in ("audio","video"):
                self.tags.append((tag,dict(attrs)))
    parsed=Media();parsed.feed(page)
    rows = []
    for tag,attrs in parsed.tags:
        if tag=="video" and attrs.get("data-has-audio")!="true":
            continue
        src=attrs.get("src")
        if not src:
            return None
        url=urlsplit(src)
        if url.scheme or url.netloc:
            return None
        attrs={k:v if v is not None else "" for k,v in attrs.items()}
        attrs["muted"]="muted" in attrs
        rows.append({"file":identity(Path(project)/unquote(url.path)),"attrs":attrs})
    if not rows or any(r["file"] is None for r in rows):
        return None
    return rows


def stream_hash(path, kind="a"):
    p = subprocess.run([ffmpeg_bin(), "-v", "error", "-i", str(path), "-map", f"0:{kind}:0",
                        "-c", "copy", "-f", "hash", "-hash", "sha256", "-"],
                       capture_output=True, text=True, check=True)
    return p.stdout.strip()


def packet_hash(path):
    import hashlib
    p = subprocess.run([ffprobe_bin(), "-v", "error", "-select_streams", "a:0",
                        "-show_entries", "packet=pts,dts,duration,size", "-of", "csv=p=0", str(path)],
                       capture_output=True, check=True)
    return hashlib.sha256(p.stdout).hexdigest()


def copy_audio(video, donor, out):
    """Без пережатия; проверка аудио, его времени и неизменности нового видеопотока."""
    video, donor, out = Path(video), Path(donor), Path(out)
    tmp = out.with_name(f".{out.stem}.audio-copy.part.mp4")
    before = stream_hash(video, "v")
    try:
        subprocess.run([ffmpeg_bin(), "-v", "error", "-y", "-i", str(video), "-i", str(donor),
                        "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(tmp)], check=True)
        if stream_hash(tmp) != stream_hash(donor) or packet_hash(tmp) != packet_hash(donor) or stream_hash(tmp, "v") != before:
            raise ValueError("Копирование звука изменило поток или синхронизацию; файл не отдан")
        tmp.replace(out)
    finally:
        tmp.unlink(missing_ok=True)
