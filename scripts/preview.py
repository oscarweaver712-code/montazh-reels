"""Короткая проба начала со звуком. Не пишет в output и не меняет страницу/исходники."""
import argparse
import re
import time
import uuid
from pathlib import Path

import host
from common import ROOT, WORK_DIR, require_queue, probe
from compose import HYPERFRAMES, STUDIO, compose
from render_reel import run_logged, Failed


def clipped_page(page, seconds):
    pattern = r'(<[^>]+\bid="root"[^>]*\bdata-duration=")[^"]+'
    page, n = re.subn(pattern, lambda m: m[1] + str(seconds), page, count=1)
    if n != 1:
        raise ValueError("Не найден корень композиции: проба не создана")
    # Компилятор читает медиатеги до выполнения JS. Будущие клипы убираются
    # из самой разметки, иначе проверка покрытия потребует кадры за концом пробы.
    def clip_media(match):
        element=match[0]
        opening=element[:element.index(">")+1]
        attrs={key:a or b for key,a,b in re.findall(r'([\w-]+)=(?:"([^"]*)"|\'([^\']*)\')',opening)}
        if "data-duration" not in attrs:
            return element
        start=float(attrs.get("data-start",0))
        if start>=seconds:
            return ""
        duration=min(float(attrs["data-duration"]),seconds-start)
        clipped=re.sub(r'data-duration=(?:"[^"]*"|\'[^\']*\')',f'data-duration="{duration}"',opening)
        return clipped+element[len(opening):]
    page=re.sub(r'<(video|audio)\b[^>]*>[\s\S]*?</\1\s*>',clip_media,page)
    # Обрезаем копию, а не исходный таймлайн. Ранние состояния и исходный звук сохраняются.
    js = f"""<script>
const previewEnd={seconds};
const previewTimeline=window.__timelines.main;
for(const child of previewTimeline.getChildren(false,true,true)){{
 if(child.startTime()>=previewEnd)previewTimeline.remove(child);
}}
for(const el of document.querySelectorAll('video[data-duration],audio[data-duration]')){{
 const start=+el.dataset.start||0;
 if(start>=previewEnd)el.remove();
 else el.dataset.duration=Math.min(+el.dataset.duration,previewEnd-start);
}}
</script>"""
    return page.replace("</body>", js + "\n</body>")


def render(stem, seconds=12):
    require_queue("короткая проба со звуком")
    if not 0 < seconds <= 15:
        raise ValueError("Проба — от одного кадра до 15 секунд")
    seconds = round(seconds*30)/30
    if seconds < 1/30:
        raise ValueError("Проба должна содержать хотя бы один кадр")
    from verify_page import verify
    import editorial_qc
    compose(stem)
    if verify(stem):
        raise ValueError("Исходная страница не прошла проверку; проба не запускается")
    editorial_qc.check(stem)
    project = STUDIO / stem
    duration = float(re.search(r'id="root"[^>]*data-duration="([\d.]+)"', (project/"index.html").read_text(encoding="utf-8"))[1])
    seconds = min(seconds, duration)
    tag = uuid.uuid4().hex[:10]
    composition = project / f"preview-{tag}.html"
    out = WORK_DIR / stem / f"preview-{tag}.mp4"
    log = WORK_DIR / stem / f"preview-{tag}.log"
    try:
        composition.write_text(clipped_page((project/"index.html").read_text(encoding="utf-8"), seconds), encoding="utf-8")
        editorial_qc.check(stem,composition,frames=round(seconds*30))
        code = run_logged([host.tool("npx"), "--yes", HYPERFRAMES, "render", "--workers", "1",
                           "--strict", "--quality", "draft", "--composition", composition.name,
                           "-o", str(out)], project, log)
        if code or not out.exists():
            raise Failed(f"Проба не собралась; журнал {log.relative_to(ROOT)}")
        info = probe(out)
        if abs(info["duration"]-seconds)>2/30 or not info.get("has_audio"):
            raise Failed("Проба с неправильной длиной или без звука")
        print(f"✓ короткая проба: {out.relative_to(ROOT)} · {seconds:.3f} с")
        return out
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    finally:
        composition.unlink(missing_ok=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("stem")
    p.add_argument("--seconds", type=float, default=12)
    a = p.parse_args()
    try:
        render(a.stem, a.seconds)
    except (ValueError, RuntimeError, Failed) as e:
        p.exit(1, f"✗ {e}\n")
