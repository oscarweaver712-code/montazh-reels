"""Повторяемая механика ведущего с видеорядом. Сюжет и настройки хранятся у клиента.

Montage.presenter(profile): shots — asset/start_frame/end_frame/why,
circle — center/diameter/scale, full — scale/x/y, captions — width/top/bottom/size/min_size.
Все цвета/шрифты берутся из DESIGN.md. Старые page.py не мигрируются автоматически.
"""
import json
import math
import re
from pathlib import Path

from common import ROOT, WORK_DIR, probe
from workflow import merge_windows


def resolve_profile(profile, project_root=None):
    from workflow import read_json
    import copy
    if not isinstance(profile,dict):
        raise ValueError("Профиль выпуска должен быть объектом")
    defaults=read_json(Path(project_root)/"editorial.json",{}) if project_root else {}
    if not isinstance(defaults,dict) or set(defaults)-{"circle","full","captions","music"}:
        raise ValueError("В профиле клиента допустимы только circle/full/captions/music; сюжет задаётся каждому ролику")
    if any(value is not None and not isinstance(value,dict) for key,value in defaults.items()):
        raise ValueError("Настройки общего профиля должны быть объектами")
    if set((defaults.get("music") or {}))-{"calibrate","target_db","fade"}:
        raise ValueError("Трек и его начало выбираются отдельно для каждого выпуска")
    out=copy.deepcopy(defaults)
    for key,value in profile.items():
        out[key]={**out.get(key,{}),**value} if isinstance(value,dict) and isinstance(out.get(key),dict) else copy.deepcopy(value)
    if any(key in out and not isinstance(out[key],dict) for key in ("circle","full","captions")) or (out.get("music") is not None and not isinstance(out.get("music"),dict)):
        raise ValueError("Геометрия, титры и музыка должны быть объектами")
    out["full"]={"scale":1,"x":0,"y":0,**out.get("full",{})}
    return out


def apply_gains(page, music_gain, speech_gain):
    if any(not math.isfinite(value) or not 0<value<=1 for value in (music_gain,speech_gain)):
        raise ValueError("Явные уровни музыки и речи должны быть больше 0 и не больше 1")
    def gain_tag(match):
        tag=match[0]
        value=music_gain if 'id="sfx-bgm"' in tag else speech_gain if 'data-has-audio="true"' in tag else None
        if value is None:
            return tag
        if re.search(r'\sdata-automation\s*=',tag):
            raise ValueError("Статический баланс несовместим с лентой громкости: сначала выбрать один способ сведения")
        tag=re.sub(r'\sdata-volume=(?:"[^"]*"|\'[^\']*\')',"",tag)
        return tag[:-1]+f' data-volume="{value}">'
    return re.sub(r"<(?:audio|video)\b[^>]*>",gain_tag,page)


def validate(profile, frames):
    if not isinstance(profile,dict) or not isinstance(profile.get("shots",[]),list):
        raise ValueError("Профиль должен быть объектом, shots — списком сцен")
    shots = profile.get("shots", [])
    for row in shots:
        if not isinstance(row,dict) or not {"id","asset","start_frame","end_frame","why"}<=row.keys():
            raise ValueError("Сцена: нужны id, asset, start_frame, end_frame и why")
        if not isinstance(row["id"],str) or not isinstance(row["asset"],str):
            raise ValueError("id и asset должны быть строками")
        if type(row["start_frame"]) is not int or type(row["end_frame"]) is not int:
            raise ValueError("Границы сцены задаются целыми номерами кадров")
    previous, ids = 0, set()
    for s in sorted(shots, key=lambda r: r["start_frame"]):
        a, b = s["start_frame"], s["end_frame"]
        if type(a) is not int or type(b) is not int or not previous <= a < b <= frames:
            raise ValueError("Видеоряд: нужны непересекающиеся целые кадры внутри ролика")
        if not re.fullmatch(r"[a-zA-Z][\w-]*", s["id"]) or s["id"] in ids:
            raise ValueError("Видеоряд: нужны уникальные идентификаторы сцен")
        if not str(s.get("why", "")).strip():
            raise ValueError("Видеоряд: у каждой вставки нужна смысловая задача")
        previous = b
        ids.add(s["id"])
    return shots


def face_centers(data):
    import numpy as np
    from scipy.ndimage import gaussian_filter1d, median_filter
    raw = data["frames"]
    if abs(float(data["fps"])-30)>1e-6:
        raise ValueError("Трек ведущего должен соответствовать 30 fps подготовленного дубля")
    valid = [i for i, row in enumerate(raw) if row is not None]
    if not valid:
        raise ValueError("Нет трека лица: живой круг не строится по догадке")
    axes = [np.interp(np.arange(len(raw)), valid, [raw[k][j] for k in valid]) for j in (0, 1)]
    axes = [median_filter(axis, size=5, mode="nearest") for axis in axes]
    smooth = [np.clip(gaussian_filter1d(axis, 1, mode="nearest"), axis - 6, axis + 6) for axis in axes]
    return np.stack(smooth, axis=1).round(3).tolist()


def circle_js(points, windows, fps, center, scale, full):
    js = "const REELS_FACE=" + json.dumps(points) + ";\n"
    js += "const REELS_CIRCLE=REELS_FACE.map(([x,y],k)=>{const c=window.CAMERA[Math.min(k,window.CAMERA.length-1)];"
    js += f"return [{center[0]}-{scale}*(x*c[2]+c[0]),{center[1]}-{scale}*(y*c[2]+c[1])];}});\n"
    js += f"tl.set('#stage',{json.dumps(full)},0);\n"
    for a, b in windows:
        js += f"tl.set('#stage',{{scale:{scale},x:REELS_CIRCLE[{a}][0],y:REELS_CIRCLE[{a}][1]}},({a}/{fps}));\n"
        if b - a > 1:
            js += f"tl.to('#stage',{{keyframes:REELS_CIRCLE.slice({a+1},{b}).map(([x,y])=>({{x,y,duration:1/{fps},ease:'none'}})),immediateRender:false}},({a}/{fps}));\n"
        js += f"tl.set('#stage',{json.dumps(full)},({b}/{fps}));\n"
    return js


def configure(m, profile):
    profile=resolve_profile(profile,m.project.home.root if hasattr(m,"project") else None)
    if (m.width, m.height) != (1080, 1920):
        raise ValueError("Профиль ведущего пока поддерживает 1080×1920")
    if not m.design:
        raise ValueError("Профилю ведущего нужен DESIGN.md с файловыми шрифтами")
    if (profile.get("music") or {}).get("track") and not m.cfg.get("music"):
        raise ValueError("Профиль просит музыку, а project.json → music выключен; сначала согласовать настройки")
    fps = 30
    shots = validate(profile, round(m.duration * fps))
    circle = profile.get("circle", {})
    center, diameter, scale = circle.get("center", [270, 420]), circle.get("diameter", 360), circle.get("scale", .32)
    full = profile.get("full", {"scale": 1, "x": 0, "y": 0})
    if not .1 <= scale <= 1 or not 100 <= diameter <= 800 or full["scale"] < 1:
        raise ValueError("Некорректная геометрия ведущего")
    if any(not math.isfinite(float(v)) for v in [*center, diameter, scale, *full.values()]):
        raise ValueError("Геометрия должна содержать конечные числа")
    if center[0] - diameter/2 < 0 or center[0] + diameter/2 > m.width or center[1] - diameter/2 < 0 or center[1] + diameter/2 > m.height:
        raise ValueError("Круг выходит за кадр")
    windows = merge_windows([[s["start_frame"], s["end_frame"]] for s in shots])
    for s in shots:
        asset = (WORK_DIR / m.stem / "materials" / s["asset"]).resolve()
        if not asset.is_relative_to((WORK_DIR / m.stem / "materials").resolve()) or not asset.is_file():
            raise ValueError(f"Нет материала сцены {s['id']} или путь выходит из materials/")
        a, b, pid = s["start_frame"], s["end_frame"], s["id"]
        if probe(asset)["duration"]+1/30 < (b-a)/fps:
            raise ValueError(f"Материал сцены {pid} короче назначенного окна")
        from html import escape
        m.behind(f'<div id="stock-{pid}" class="reels-stock" data-presenter-background="true"><video id="stock-video-{pid}" src="assets/materials/{escape(s["asset"], quote=True)}" muted playsinline data-start="{a/fps}" data-duration="{(b-a)/fps}" data-track-index="2"></video></div>')
        m.js(f"tl.set('#stock-{pid}',{{opacity:1}},({a}/{fps}));tl.set('#stock-{pid}',{{opacity:0}},({b}/{fps}));")
    # Круг сохраняет человека видимым; cutaways не уменьшают реальную долю лица.
    accent = m.design.colors["accent"]
    m.tk.captions = dict(m.tk.captions or {})
    m.tk.captions.update({"mode": profile.get("captions",{}).get("mode","karaoke"), "case": "upper", "animation": "none",
                          "color": m.design.colors["text"], "highlight": accent,
                          "box": False, "stroke": 0, "active_box": "", "accent_scale": 1.0})
    m.front('<div id="reels-circle-ring" data-hold="Контур живого ведущего только во время видеоряда"></div>')
    m.css(f"""#portrait-window{{position:absolute;inset:0;z-index:2;clip-path:inset(0);pointer-events:none}}
#stage{{position:absolute;left:0;top:0;width:1080px;height:1920px;transform-origin:0 0;transform:matrix({full['scale']},0,0,{full['scale']},{full['x']},{full['y']})}}
#behind{{z-index:1}} #front{{z-index:4}}
.reels-stock{{position:absolute;inset:0;opacity:0;overflow:hidden}}
.reels-stock video{{width:100%;height:100%;object-fit:cover}}
#reels-circle-ring{{position:absolute;opacity:0;left:{center[0]-diameter/2}px;top:{center[1]-diameter/2}px;width:{diameter}px;height:{diameter}px;border:3px solid {accent};border-radius:50%}}
""")
    points = face_centers(json.loads((WORK_DIR / m.stem / "aroll.faces.json").read_text(encoding="utf-8")))
    if len(points) < round(m.duration * fps):
        raise ValueError("Трек лица короче дубля")
    m.js(circle_js(points, windows, fps, center, scale, full))
    for a, b in windows:
        m.js(f"tl.set('#portrait-window',{{clipPath:'circle({diameter/2}px at {center[0]}px {center[1]}px)'}},({a}/{fps}));tl.set('#reels-circle-ring',{{opacity:1}},({a}/{fps}));tl.set('#portrait-window',{{clipPath:'inset(0)'}},({b}/{fps}));tl.set('#reels-circle-ring',{{opacity:0}},({b}/{fps}));")
    return {"circle_windows": [[a/fps, b/fps] for a, b in windows],
            "circle_geometry": {"center": center, "diameter": diameter},
            "editorial": profile}


def caption_layout(chunks, font_path, faces, windows, full, cfg):
    from PIL import ImageFont
    width, top, bottom = cfg.get("width", 580), cfg.get("top", 1205), cfg.get("bottom", 1372)
    result = []
    for c in chunks:
        boxes = [box for t, *box in faces if c["t0"] <= t < c["t1"]
                 and not any(a <= t < b for a, b in windows)]
        y = max([top] + [math.ceil(box[3] * full["scale"] + full["y"] + 24) for box in boxes])
        for size in range(cfg.get("size", 74), cfg.get("min_size", 40) - 1, -1):
            font = ImageFont.truetype(str(font_path), size)
            lines = [""]
            for word in c["text"].upper().split():
                text = (lines[-1] + " " + word).strip()
                if font.getlength(text) > width - 4 and lines[-1]:
                    lines.append(word)
                else:
                    lines[-1] = text
            if len(lines) <= 2 and all(font.getlength(s) <= width - 4 for s in lines) and y + len(lines)*size*1.1 <= bottom:
                result.append({"fs": size, "y": y})
                break
        else:
            raise ValueError(f"Титр не помещается без лица: «{c['text']}» — нужен другой план или видеоряд")
    return result


def finalize(m, page, director):
    profile = director["editorial"]
    if m.stage_fx or m.splits:
        raise ValueError("Живой круг и другая деформация stage требуют отдельной режиссёрской сборки")
    page = page.replace('      <div id="cam-bg" class="cam">', '      <div id="portrait-window"><div id="stage">\n      <div id="cam-bg" class="cam">', 1)
    page = page.replace('      <div id="behind" class="layer">', '      </div></div>\n      <div id="behind" class="layer">', 1)
    import compose
    import verify_page
    full = profile.get("full", {"scale": 1, "x": 0, "y": 0})
    cfg = profile.get("captions", {})
    sc = compose.scene(m.stem,variant=m.variant)
    layout = caption_layout(sc["chunks"], m.design.font_paths["caption"],
                            verify_page.face_track(ROOT / "studio" / m.tk.project, step=1/30),
                            director["circle_windows"], full, cfg)
    pre = "const REELS_CAPS=" + json.dumps(layout) + ";window.CAPTIONS.forEach((c,k)=>Object.assign(c,REELS_CAPS[k]));\n"
    anchor = "      const tl = gsap.timeline({ paused: true });"
    if anchor not in page or 'id="portrait-window"' not in page:
        raise ValueError("Разметка kit изменилась: профиль ведущего не применён")
    page = page.replace(anchor, pre + anchor, 1)
    page = page.replace("tl.set(el, { opacity: 1 }, c.t0);", "if(c.t0===0){tl.fromTo(el,{opacity:1},{opacity:1,duration:c.t1,immediateRender:true,ease:'none'},0);}else{tl.set(el,{opacity:1},c.t0);}")
    page = re.sub(r'CAP_HL = "[^"]+"', lambda _: 'CAP_HL = ' + json.dumps(m.design.colors["accent"]), page)
    width = cfg.get("width", 580)
    css = f"#caps .cap{{left:{540-width/2}px;width:{width}px;transform:none;line-height:1.1;text-align:center}}"
    page = page.replace("</style>", css + "\n</style>", 1)
    page = page.replace(f'data-duration="{m.duration:.3f}"', f'data-duration="{m.duration}"')
    mix = profile.get("music") or {}
    speech_gain=music_gain=None
    if mix.get("calibrate"):
        import audio_mix
        import kit
        from workflow import write_json
        if m.cfg.get("music_duck"):
            raise ValueError("Автокалибровка статической подложки несовместима с music_duck")
        track = mix.get("track")
        if not track:
            raise ValueError("Для калибровки нужно выбрать музыкальный трек выпуска")
        values = audio_mix.calibrate(WORK_DIR/m.stem/"aroll.mp4", WORK_DIR/m.stem/"materials"/track,
                                     m.duration, mix.get("target_db", -22), mix.get("start", 0), mix.get("fade", 1.5))
        maximum = kit.material_gain(m.stem, track, kit.bgm_level(m.stem))
        speech_gain = min(1.0, maximum/values["gain"])
        music_gain = values["gain"]*speech_gain
        write_json(WORK_DIR/m.stem/"audio-mix.json", {**values, "speech_gain":speech_gain,"music_gain":music_gain})
    elif "gain" in mix:
        music_gain=float(mix["gain"]);speech_gain=float(mix.get("speech_gain",1))
    if music_gain is not None:
        page=apply_gains(page,music_gain,speech_gain)
    import timeline
    return timeline.patch_page(page,sc["edits"],fps=30)


def build(stem):
    from montage import Montage
    from workflow import read_json
    profile = read_json(WORK_DIR/stem/"editorial.json")
    if not profile or not profile.get("concept", {}).get("idea"):
        raise ValueError("Нужен editorial.json с собственной concept.idea и планом ролика")
    concept = profile["concept"]
    if any(not str(concept.get(k,"")).strip() for k in ("idea","motif","hook","novelty")):
        raise ValueError("Нужны concept.idea/motif/hook/novelty именно этого ролика")
    import projects
    owner = projects.of(stem).name
    normalize = lambda s: " ".join(re.findall(r"[\w]+",str(s).lower()))
    recent = sorted(WORK_DIR.glob("*/director.json"),key=lambda p:p.stat().st_mtime,reverse=True)
    checked=0
    for path in recent:
        if path.parent.name==stem:
            continue
        try:
            if projects.of(path.parent.name).name!=owner:
                continue
        except projects.ProjectError:
            continue
        old=read_json(path,{}).get("concept",{})
        if normalize(old.get("idea"))==normalize(concept["idea"]) or (
                normalize(old.get("hook"))==normalize(concept["hook"]) and normalize(old.get("motif"))==normalize(concept["motif"])):
            raise ValueError(f"Идея/хук повторяют {path.parent.name}; общая механика не заменяет новую режиссуру")
        checked+=1
        if checked>=5:
            break
    m = Montage(stem)
    m.hook(None, profile["concept"].get("hook", "Прямой хук ведущего"))
    m.presenter(profile)
    mix = m._presenter["editorial"].get("music") or {}
    return m.build(profile["concept"]["idea"], framing=profile.get("framing", False), cutout=False,
                   text_fixes={int(k):v for k,v in profile.get("text_fixes", {}).items()},
                   track=mix.get("track"), music_start=mix.get("start", 0), music_fade=mix.get("fade", 1.5),
                   director_extra={"concept":profile["concept"]})


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Сборка ведущего из work/<имя>/editorial.json")
    p.add_argument("stem")
    a = p.parse_args()
    try:
        import compose
        compose.compose(a.stem)
        build(a.stem)
        compose.compose(a.stem)
    except (ValueError, OSError) as e:
        p.exit(1, f"✗ {e}\n")
