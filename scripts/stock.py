#!/usr/bin/env python3
"""Стоки для перебивок: поиск листом превью, скачивание с лицензией, кусок под вертикальный кадр ролика.

Источники — бесплатные без указания автора: Coverr (Coverr License, https://coverr.co/license — у бесплатных клипов есть
original.mp4, часто 4K) и Mixkit (Stock Video Free License, https://mixkit.co/license/#videoFree — бесплатно отдаёт
720p, старые клипы — 4K). Платные «premium» Coverr пропускаются. Стиль «Живой отзыв» (scripts/testimonial.py) ставит
готовый кусок перебивкой; инструменты были в work/IMG_6668 (13.10.2026) и не попадали в git — теперь здесь.

  .venv/bin/python scripts/stock.py sheet IMG_9665 coverr "worried woman phone" "autumn leaves"
                                                     → work/IMG_9665/broll/cv_<запрос>.jpg и .txt (номер → slug)
  .venv/bin/python scripts/stock.py sheet IMG_9665 mixkit "hourglass"     → mx_<запрос>.jpg (номер → id)
  .venv/bin/python scripts/stock.py sheet IMG_9665 pixabay "graduation"    → pi_<запрос>.jpg: только те, у которых есть
                                                     файл не мутнее 720p во весь кадр (4K → 1080p; ключ — scripts/keys.py)
  .venv/bin/python scripts/stock.py sheet IMG_9665 pexels "graduation dress"  → pe_<запрос>.jpg: только вертикальные,
                                                     не мутнее 720p во весь кадр (ключ — scripts/keys.py, у каждого свой)
  .venv/bin/python scripts/stock.py get IMG_9665 pexels 3195394 gown       → самый лёгкий файл, который даёт 1080p
  .venv/bin/python scripts/stock.py get IMG_9665 coverr coverr-worried-woman-talking-on-phone-in-city phone
  .venv/bin/python scripts/stock.py get IMG_9665 mixkit 28889 hourglass   → broll/<имя>.mp4 + <имя>.md (лицензия)
  .venv/bin/python scripts/stock.py fit IMG_9665 phone --from 0.4 --dur 3.0 --x 0.52
                                                     → materials/broll-phone.mp4: 1080×1920, 30 к/с, без звука
  .venv/bin/python scripts/stock.py take IMG_3666 phone --from 0.4 --dur 4 --x 0.5 --say "…" --shot "…"
                                                     → footage/phone.mp4 + takes.json: автопилот ставит его как клип
                                                       (kind clip) вместо Flow; тяжёлое — через очередь

--x — где центр окна 9:16 по ширине исходника (доля): объект клипа, а не середина кадра. Клип 1080p в вертикали
растягивается ×1,8 — мягче 4K дубля: держи перебивку коротко (1–2,5 с) и с наездом.
"""
import argparse
import io
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host  # noqa: E402
from common import (QUALITY_FLOOR, QUALITY_GOOD, WORK_DIR, ffmpeg_bin, ffprobe_bin, probe, require_queue,  # noqa: E402
                    sharpness, vertical_crop)

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 Chrome/126 Safari/537.36"}
LICENSE = {
    "coverr": "Coverr License (https://coverr.co/license): бесплатно, в том числе коммерческое, без указания автора",
    "mixkit": "Mixkit Stock Video Free License (https://mixkit.co/license/#videoFree): коммерческое, без указания автора",
    "pexels": ("Pexels License (https://www.pexels.com/license/): бесплатно, в том числе коммерческое, без указания автора; "
               "нельзя продавать без изменений и показывать узнаваемых людей в дурном свете"),
}
LICENSE["pixabay"] = ("Pixabay Content License (https://pixabay.com/service/license-summary/): бесплатно, в том числе "
                      "коммерческое, без указания автора; нельзя продавать без изменений и показывать людей в дурном свете")
PEXELS = "https://api.pexels.com/videos"


def pixabay_api(params: dict) -> dict:
    """Поиск видео Pixabay со своим ключом (scripts/keys.py); ключ у них — параметр адреса, так устроен их API."""
    import json
    import urllib.error
    import keys
    try:
        key = keys.require("pixabay")
    except keys.KeyMissing as e:
        raise StockError(str(e)) from None
    url = "https://pixabay.com/api/videos/?" + urllib.parse.urlencode({"key": key, **params})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise StockError({400: "Pixabay не принял запрос или ключ — keys.py setup заново",
                          429: "лимит Pixabay кончился (100 запросов в минуту) — подожди минуту"}.get(
                              e.code, f"Pixabay ответил {e.code}")) from None


def pixabay_files(hit: dict) -> list:
    """Варианты файла ролика Pixabay (large ≈ 4K, medium ≈ 1080p, …) в виде файлов Pexels — для pexels_pick."""
    return [{"width": v.get("width"), "height": v.get("height"), "link": v.get("url"), "file_type": "video/mp4"}
            for v in (hit.get("videos") or {}).values() if v.get("url")]


class StockError(Exception):
    """Понятная ошибка для человека."""


def fetch(url: str) -> bytes:
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120).read()


def folder(stem: str) -> Path:
    path = WORK_DIR / stem / "broll"
    path.mkdir(parents=True, exist_ok=True)
    return path


def pexels_api(path: str) -> dict:
    """Запрос к API Pexels со своим ключом (scripts/keys.py): 200 в час, 20 000 в месяц на ключ."""
    import json
    import urllib.error
    import keys
    try:
        key = keys.require("pexels")
    except keys.KeyMissing as e:
        raise StockError(str(e)) from None
    req = urllib.request.Request(f"{PEXELS}/{path}", headers={**UA, "Authorization": key})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise StockError({401: "Pexels не принял ключ — keys.py setup заново",
                          429: "лимит Pexels на этот час кончился (200 запросов) — через час или Mixkit/Coverr"}.get(
                              e.code, f"Pexels ответил {e.code}")) from None


def pexels_pick(files: list) -> dict | None:
    """Какой файл Pexels брать: самый лёгкий из тех, что во весь вертикальный кадр дают 1080p; таких нет — самый чёткий
    не мутнее 720p; и таких нет — None (common.sharpness, 23.10.2026)."""
    rated = [(sharpness(*vertical_crop(f["width"], f["height"]), 1080, 1920), f["width"] * f["height"], f)
             for f in files if f.get("width") and f.get("height") and f.get("file_type", "video/mp4") == "video/mp4"]
    good = [r for r in rated if r[0] >= QUALITY_GOOD]
    if good:
        return min(good, key=lambda r: r[1])[2]
    ok = [r for r in rated if r[0] >= QUALITY_FLOOR]
    return max(ok, key=lambda r: (r[0], r[1]))[2] if ok else None


def search(source: str, query: str) -> list:
    """[(ключ, адрес превью)] по запросу: ключ — slug Coverr, id Mixkit или id Pexels."""
    if source == "pixabay":                     # только те, у которых есть файл не мутнее 720p во весь кадр
        data = pixabay_api({"q": query, "per_page": 40, "safesearch": "true"})
        out = []
        for hit in data.get("hits", []):
            thumb = next((v.get("thumbnail") for v in (hit.get("videos") or {}).values() if v.get("thumbnail")), None)
            if thumb and pexels_pick(pixabay_files(hit)):
                out.append((str(hit["id"]), thumb))
        return out[:24]
    if source == "pexels":                      # только вертикальные и не меньше Full HD — мыло не показываем вовсе
        data = pexels_api("search?" + urllib.parse.urlencode({"query": query, "orientation": "portrait",
                                                               "size": "medium", "per_page": 24}))
        return [(str(v["id"]), v["image"]) for v in data.get("videos", []) if pexels_pick(v.get("video_files") or [])]
    if source == "coverr":
        html = fetch("https://coverr.co/s?" + urllib.parse.urlencode({"q": query})).decode("utf-8", "replace")
        slugs = list(dict.fromkeys(s for s in re.findall(r"cdn\.coverr\.co/videos/([a-z0-9-]+)/", html) if "premium" not in s))
        return [(s, f"https://cdn.coverr.co/videos/{s}/thumbnail?width=385") for s in slugs[:24]]
    # Mixkit поиск по ?q= игнорирует — запрос живёт в адресе /discover/<слова>/
    slug = urllib.parse.quote(re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-"))
    html = fetch(f"https://mixkit.co/free-stock-video/discover/{slug}/").decode("utf-8", "replace")
    found = dict.fromkeys(re.findall(r"assets\.mixkit\.co/videos/(\d+)/\1-thumb-360-(\d+)\.jpg", html))
    return [(vid, f"https://assets.mixkit.co/videos/{vid}/{vid}-thumb-360-{frame}.jpg") for vid, frame in list(found)[:24]]


def sheet(stem: str, source: str, query: str) -> Path:
    from PIL import Image, ImageDraw
    thumbs = []
    for key, url in search(source, query):
        try:
            thumbs.append((key, Image.open(io.BytesIO(fetch(url))).convert("RGB")))
        except Exception:
            continue
    if not thumbs:
        raise StockError(f"«{query}» в {source}: ничего не нашлось — перефразируй по-английски")
    w, h, cols = 300, 169, 4
    canvas = Image.new("RGB", (w * cols, (h + 34) * ((len(thumbs) + cols - 1) // cols)), "black")
    for k, (key, im) in enumerate(thumbs):
        im.thumbnail((w, h))
        x, y = (k % cols) * w, (k // cols) * (h + 34)
        canvas.paste(im, (x, y))
        name = key.removeprefix("coverr-")
        ImageDraw.Draw(canvas).text((x + 3, y + h + 2), f"{k:02d} {name[:44]}", fill="yellow")
        ImageDraw.Draw(canvas).text((x + 3, y + h + 16), name[44:88], fill="yellow")
    out = folder(stem) / f"{source[:2]}_{re.sub(r'[^a-z0-9]+', '_', query.lower())}.jpg"
    canvas.save(out)
    out.with_suffix(".txt").write_text("\n".join(f"{k:02d} {key}" for k, (key, _) in enumerate(thumbs)) + "\n",
                                       encoding="utf-8")
    return out


def get(stem: str, source: str, key: str, name: str) -> Path:
    if source == "pixabay":
        hits = pixabay_api({"id": int(key)}).get("hits") or []
        best = pexels_pick(pixabay_files(hits[0])) if hits else None
        if not best:
            raise StockError(f"pixabay {key}: нет такого ролика или файла не мутнее {QUALITY_FLOOR}p во весь кадр")
        urls = [(f"{best['width']}×{best['height']}", best["link"])]
        page = hits[0].get("pageURL") or f"https://pixabay.com/videos/id-{key}/"
    elif source == "pexels":
        video = pexels_api(f"videos/{int(key)}")
        best = pexels_pick(video.get("video_files") or [])
        if not best:
            raise StockError(f"pexels {key}: нет файла не мутнее {QUALITY_FLOOR}p во весь вертикальный кадр")
        author = (video.get("user") or {}).get("name", "")
        urls = [(f"{best['width']}×{best['height']}", best["link"])]
        page = (video.get("url") or f"https://www.pexels.com/video/{key}/") + (f", автор {author}" if author else "")
    elif source == "coverr":
        urls = [(r, f"https://cdn.coverr.co/videos/{key}/{r}.mp4") for r in ("original", "2160p", "1080p")]
        page = f"https://coverr.co/videos/{key}"
    else:
        urls = [(r, f"https://assets.mixkit.co/videos/{key}/{key}-{r}.mp4") for r in ("2160", "1440", "1080", "720")]
        page = f"https://mixkit.co/free-stock-video/{key}/"
    return download(stem, source, key, name, urls, page)


def download(stem: str, source: str, key: str, name: str, urls: list, page: str) -> Path:
    """Первый скачавшийся из [(разрешение, адрес)] → broll/<имя>.mp4 и .md с источником и лицензией. Мутнее 720p во весь
    вертикальный кадр — файл удаляется, громкий отказ."""
    for res, url in urls:
        try:
            data = fetch(url)
            break
        except Exception:
            continue
    else:
        raise StockError(f"не скачалось видео {key} с {source}")
    out = folder(stem) / f"{name}.mp4"
    out.write_bytes(data)
    info = probe(out)
    p = sharpness(*vertical_crop(info["width"], info["height"]), 1080, 1920)
    if p < QUALITY_FLOOR:                   # не складывать мыло: во весь вертикальный кадр его всё равно не взять
        out.unlink()
        raise StockError(f"{source} {key}: лучшее, что отдают, — {info['width']}×{info['height']}; во весь вертикальный "
                         f"кадр это {p}p, ниже {QUALITY_FLOOR}p — не берём. Нужен вертикальный исходник или 4K")
    out.with_suffix(".md").write_text(f"{source}, {key} ({res}): {page} — {LICENSE[source]}.\n", encoding="utf-8")
    return out


def remote_dims(stem: str, url: str) -> tuple | None:
    """(ширина, высота, длительность) ролика по первым 2 МБ файла — без скачивания целиком; не вышло — None.
    У Coverr и Mixkit размер в превью не написан, а 4K целиком на пробу — сотни мегабайт."""
    probe_file = folder(stem) / ".probe.mp4"
    try:
        req = urllib.request.Request(url, headers={**UA, "Range": "bytes=0-2000000"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            probe_file.write_bytes(resp.read(2_000_001))
        out = subprocess.run([ffprobe_bin(), "-v", "error", "-select_streams", "v:0", "-show_entries",
                              "stream=width,height:format=duration", "-of", "json", str(probe_file)],
                             capture_output=True, encoding="utf-8", errors="replace")
        import json
        info = json.loads(out.stdout or "{}")
        stream = (info.get("streams") or [{}])[0]
        if not stream.get("width"):
            return None
        return int(stream["width"]), int(stream["height"]), float((info.get("format") or {}).get("duration") or 0)
    except Exception:                               # сеть, 403, обрезанный заголовок — просто не этот кандидат
        return None
    finally:
        probe_file.unlink(missing_ok=True)


def variants(source: str, key: str) -> tuple:
    """([(разрешение, адрес)] от лучшего к худшему, страница) клипа источника без ключа."""
    if source == "coverr":
        return ([(r, f"https://cdn.coverr.co/videos/{key}/{r}.mp4") for r in ("original", "2160p", "1080p")],
                f"https://coverr.co/videos/{key}")
    return ([(r, f"https://assets.mixkit.co/videos/{key}/{key}-{r}.mp4") for r in ("2160", "1440", "1080", "720")],
            f"https://mixkit.co/free-stock-video/{key}/")


AUTO_TRIES = 6           # кандидатов на запрос и источник: дальше выдача обычно уже не про то


def auto(stem: str, name: str, queries: list, dur: float, say: str) -> dict | None:
    """Сток без глаз для автопилота (24.10.2026): по запросам аналитика — первый ролик, который во весь вертикальный кадр
    даёт 1080p (иначе самый чёткий не мутнее 720p) и не короче окна; скачать, нарезать под кадр, записать в takes.json.
    Порядок: Pexels и Pixabay (если есть ключи — у них размер виден сразу), потом Mixkit по «vertical …», Coverr, Mixkit.
    Не нашлось — broll/<имя>.none с причиной и None: аналитик получит это провалом и заменит приём."""
    import keys
    need = dur + 0.6
    tried = []
    plan = ([("pexels", q) for q in queries] if keys.get("pexels") else []) \
        + ([("pixabay", q) for q in queries] if keys.get("pixabay") else []) \
        + [("mixkit", f"vertical {q}") for q in queries] + [("coverr", q) for q in queries] + [("mixkit", q) for q in queries]
    for source, query in plan:
        try:
            found = search(source, query)[:AUTO_TRIES]
        except (StockError, OSError) as e:
            tried.append(f"{source} «{query}»: {e}")
            continue
        best = None
        for key, _ in found:
            if source in ("pexels", "pixabay"):
                try:
                    clip = get(stem, source, key, name)
                except StockError as e:
                    tried.append(str(e))
                    continue
                info = probe(clip)
                if float(info["duration"]) < need:
                    clip.unlink(missing_ok=True)
                    continue
                best = ("done", key)
                break
            urls, page = variants(source, key)
            for res, url in urls:
                dims = remote_dims(stem, url)
                if not dims:
                    continue
                w, h, length = dims
                p = sharpness(*vertical_crop(w, h), 1080, 1920)
                if p >= QUALITY_FLOOR and (not length or length >= need) and (best is None or p > best[0]):
                    best = (p, key, res, url, page)
                break                                   # лучший доступный вариант этого клипа уже измерен
            if best and best[0] != "done" and best[0] >= QUALITY_GOOD:
                break
        if not best:
            tried.append(f"{source} «{query}»: годного нет")
            continue
        if best[0] != "done":
            _, key, res, url, page = best
            download(stem, source, key, name, [(res, url)], page)
        else:
            key = best[1]
        (folder(stem) / f"{name}.none").unlink(missing_ok=True)
        return take(stem, name, 0.3, dur, 0.5, say, f"сток {source} по запросу «{query}»")
    (folder(stem) / f"{name}.none").write_text("годного стока нет: " + "; ".join(tried)[-600:] + "\n", encoding="utf-8")
    return None


def fit(stem: str, name: str, start: float, dur: float, cx: float, destination: Path | None = None) -> Path:
    """Кусок клипа → вертикаль 1080×1920, 30 к/с, без звука, в материалы ролика (одним ffmpeg, память постоянная)."""
    src = folder(stem) / f"{name}.mp4"
    if not src.exists():
        raise StockError(f"нет клипа work/{stem}/broll/{name}.mp4 — сначала stock.py get")
    info = probe(src)
    w, h = info["width"], info["height"]
    if start + dur > info["duration"] + 0.01:
        raise StockError(f"{name}: клип {info['duration']:.1f} с, а взять {start}–{start + dur:.1f} с")
    cw = vertical_crop(w, h)[0]
    p = sharpness(cw, h, 1080, 1920)
    if p < QUALITY_FLOOR:
        raise StockError(f"{name}: {w}×{h} во весь вертикальный кадр — {p}p (из {cw} px ширины растянуто до 1080), ниже "
                         f"{QUALITY_FLOOR}p — не берём. Нужен вертикальный исходник или 4K")
    if p < QUALITY_GOOD:
        print(f"  · {name}: во весь кадр {p}p — ниже {QUALITY_GOOD}p, держи коротко и с наездом", flush=True)
    x = max(0, min(w - cw, int(round(w * cx - cw / 2))))
    if start < 0 or dur <= 0 or not 0 <= cx <= 1:
        raise StockError("Нужны положительная длина, начало ≥0 и центр кропа от 0 до 1")
    out = destination or WORK_DIR / stem / "materials" / f"broll-{name}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    vf = (f"crop={cw}:{h}:{x}:0,scale=1080:1920:flags=lanczos,unsharp=5:5:0.5:5:5:0.0,fps=30,"
          f"trim=duration={dur},setpts=PTS-STARTPTS,format=yuv420p")
    ffmpeg = ffmpeg_bin()
    tmp=out.with_name(f".{out.stem}.part{out.suffix}")
    try:
        subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{start}", "-i", str(src), "-an", "-vf", vf,
                        "-c:v", host.video_encoder(None, ffmpeg), "-b:v", "16M", "-threads", str(host.encoder_threads()),
                        str(tmp)], check=True)
        tmp.replace(out)
    except subprocess.CalledProcessError as e:
        raise StockError(f"Не удалось подготовить кроп «{name}»; прежний материал сохранён") from e
    finally:
        tmp.unlink(missing_ok=True)
    return out


def review(stem, name, start, dur, cx, say, why):
    """Подготовить конкретный кроп и пять кадров для зрительного отбора. Не принять автоматически."""
    import uuid
    import json
    from workflow import identity, write_json
    require_queue("просмотр кропа стока")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", name) or not say.strip() or not why.strip():
        raise StockError("Нужны безопасное имя, реплика и назначение вставки")
    license_path = folder(stem) / f"{name}.md"
    if not license_path.is_file():
        raise StockError("Нет источника и лицензии .md рядом со стоком")
    src = folder(stem) / f"{name}.mp4"
    info = probe(src)
    sharp = sharpness(*vertical_crop(info["width"], info["height"]), 1080, 1920)
    if sharp < QUALITY_GOOD:
        raise StockError(f"Для нового отбора нужны ≥{QUALITY_GOOD}p по месту, здесь {sharp}p")
    tag = uuid.uuid4().hex[:10]
    dest = WORK_DIR / stem / "stock-review" / tag
    dest.mkdir(parents=True, exist_ok=True)
    out = fit(stem, name, start, dur, cx, destination=dest/"clip.mp4")
    sheet = dest/"contact.jpg"
    subprocess.run([ffmpeg_bin(), "-v", "error", "-y", "-i", str(out), "-vf",
                    f"fps=5/{dur},scale=216:384,tile=5x1", "-frames:v", "1", str(sheet)], check=True)
    row = {"id": tag, "name": name, "say": say, "why": why, "source": license_path.read_text(encoding="utf-8").strip(),
           "source_identity": identity(src), "clip_identity": identity(out), "from": start, "duration": dur,
           "crop_center": cx, "sharp": sharp, "status": "needs_visual_review",
           "clip": str(out.relative_to(WORK_DIR/stem)), "sheet": str(sheet.relative_to(WORK_DIR/stem))}
    write_json(dest/"review.json", row)
    return row


def accept_review(stem, review_id):
    import projects
    import materials
    from workflow import read_json, write_json, identity
    if not re.fullmatch(r"[a-f0-9]{10}", review_id):
        raise StockError("Неверный номер просмотренного кропа")
    path = WORK_DIR / stem / "stock-review" / review_id / "review.json"
    row = read_json(path)
    if not row or identity(WORK_DIR/stem/row["clip"]) != row["clip_identity"]:
        raise StockError("Кроп отсутствует или изменился после просмотра")
    existing = row.get("asset")
    if not existing or identity(WORK_DIR/stem/"materials"/existing) != row["clip_identity"]:
        added = materials.add(stem,f"broll-review-{review_id}.mp4",WORK_DIR/stem/row["clip"])
        row["asset"] = added["name"]
    row["status"] = "accepted"
    write_json(path, row)
    catalog_path = projects.of(stem).home.root / "stock-catalog.json"
    catalog = read_json(catalog_path, {})
    catalog[f"{stem}/{review_id}"] = {**row, "used_by": stem}
    write_json(catalog_path, catalog)
    return row


def source_size(stem: str, name: str) -> tuple:
    info = probe(folder(stem) / f"{name}.mp4")
    return info["width"], info["height"]


def take(stem: str, name: str, start: float, dur: float, cx: float, say: str, shot: str) -> dict:
    """Сток на место ИИ-клипа (23.10.2026, Валера: «не используй google flow в этот раз, юзай стоки с интернета»):
    кусок под кадр → work/<имя>/footage/<имя>.mp4 и запись в takes.json, как у footage.py --take. Аналитик автопилота
    и kit.footage берут его так же, как клип Flow; в .md — честно: сток, источник и лицензия, бонусов Flow — 0."""
    import time
    import footage
    if not re.fullmatch(r"[a-z0-9_]+", name):
        raise StockError(f"имя «{name}» — только латиница, цифры и «_» (это имя файла)")
    licence = folder(stem) / f"{name}.md"
    if not licence.exists():
        raise StockError(f"нет work/{stem}/broll/{name}.md — сначала stock.py get (там источник и лицензия)")
    piece = fit(stem, name, start, dur, cx)
    out = footage.folder(stem) / f"{name}.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    piece.replace(out)
    info = probe(out)
    frames = int(round(float(info["duration"]) * footage.FPS))
    data = footage.takes(stem)
    data[name] = {"from": start, "to": round(start + dur, 3), "speed": 1.0, "frames": frames,
                  "duration": round(frames / footage.FPS, 3), "source": "stock", "credits": 0,
                  "source_name": f"broll/{name}.mp4", "sharp": sharpness(*vertical_crop(*source_size(stem, name)), 1080, 1920),
                  "taken": time.strftime("%Y-%m-%d %H:%M"), "need": dur}
    footage._save_takes(stem, data)
    (footage.folder(stem) / f"{name}.md").write_text(
        f"# {name}.mp4\n\nСток, не ИИ и не съёмка: {licence.read_text(encoding='utf-8').strip()}\nФраза: {say}\n"
        f"Кадр: {shot}\nОригинал — broll/{name}.mp4; взято {start}–{start + dur:.2f} с.\nБонусы Flow: 0.\n",
        encoding="utf-8")
    return data[name]


def main():
    host.utf8_console()
    ap = argparse.ArgumentParser(description="Стоки для перебивок: поиск, скачивание, кусок под кадр")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sheet")
    s.add_argument("stem")
    s.add_argument("source", choices=list(LICENSE))
    s.add_argument("queries", nargs="+")
    g = sub.add_parser("get")
    g.add_argument("stem")
    g.add_argument("source", choices=list(LICENSE))
    g.add_argument("key", help="slug Coverr, id Mixkit, Pexels или Pixabay — из листа превью (.txt рядом)")
    g.add_argument("name")
    f = sub.add_parser("fit")
    f.add_argument("stem")
    f.add_argument("name")
    f.add_argument("--from", dest="start", type=float, default=0.0)
    f.add_argument("--dur", type=float, required=True)
    f.add_argument("--x", type=float, default=0.5, help="центр окна 9:16 по ширине исходника, доля")
    t = sub.add_parser("take", help="сток на место ИИ-клипа: footage/<имя>.mp4 + takes.json (автопилот возьмёт как клип)")
    t.add_argument("stem")
    t.add_argument("name")
    t.add_argument("--from", dest="start", type=float, default=0.0)
    t.add_argument("--dur", type=float, required=True)
    t.add_argument("--x", type=float, default=0.5, help="центр окна 9:16 по ширине исходника, доля")
    t.add_argument("--say", required=True, help="под какую фразу ролика")
    t.add_argument("--shot", required=True, help="что в кадре — словами, для аналитика")
    u = sub.add_parser("auto", help="сток без глаз для автопилота: по запросам — годный по чёткости и длине, сразу в takes.json")
    u.add_argument("stem")
    u.add_argument("name")
    u.add_argument("--dur", type=float, required=True)
    u.add_argument("--say", required=True)
    u.add_argument("--q", nargs="+", required=True, help="запросы по-английски, от лучшего")
    r = sub.add_parser("review", help="точный кроп и лист пяти кадров; требует зрительного просмотра")
    r.add_argument("stem"); r.add_argument("name")
    r.add_argument("--from", dest="start", type=float, default=0)
    r.add_argument("--dur", type=float, required=True); r.add_argument("--x", type=float, default=.5)
    r.add_argument("--say", required=True); r.add_argument("--why", required=True)
    accept = sub.add_parser("accept-review", help="после осмотра пяти кадров занести клип в каталог проекта")
    accept.add_argument("stem"); accept.add_argument("review_id")
    a = ap.parse_args()
    try:
        if a.cmd == "review":
            print(review(a.stem, a.name, a.start, a.dur, a.x, a.say, a.why))
        elif a.cmd == "accept-review":
            print(accept_review(a.stem, a.review_id))
        elif a.cmd == "sheet":
            for q in a.queries:
                print(f"✓ {sheet(a.stem, a.source, q)}")
        elif a.cmd == "get":
            print(f"✓ {get(a.stem, a.source, a.key, a.name)}")
        elif a.cmd == "fit":
            print(f"✓ {fit(a.stem, a.name, a.start, a.dur, a.x)}")
        elif a.cmd == "auto":
            require_queue("сток для автопилота")
            try:
                got = auto(a.stem, a.name, a.q, a.dur, a.say)
            except Exception as e:              # причина — аналитику (.none), следующие стоки задачи всё равно ищутся
                (folder(a.stem) / f"{a.name}.none").write_text(f"поиск упал: {type(e).__name__}: {e}"[:600] + "\n",
                                                               encoding="utf-8")
                print(f"✗ {a.name}: поиск упал — {type(e).__name__}: {e}")
                got = None
            print(f"✓ work/{a.stem}/footage/{a.name}.mp4 — {got['duration']} с, {got.get('sharp')}p" if got
                  else f"· {a.name}: годного стока нет — work/{a.stem}/broll/{a.name}.none")
        else:
            require_queue("приём стока")
            got = take(a.stem, a.name, a.start, a.dur, a.x, a.say, a.shot)
            print(f"✓ work/{a.stem}/footage/{a.name}.mp4 — {got['duration']} с, сток")
    except StockError as e:
        sys.exit(f"✗ {e}")


if __name__ == "__main__":
    main()
