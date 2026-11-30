#!/usr/bin/env python3
"""Готовый ролик из проекта studio/<имя>/ одной командой — с громким отказом на любом шаге.

  compose (камера, субтитры) → verify_page (ничего не залипнет, ассеты на месте) →
  рендер HyperFrames (--strict: ошибка lint останавливает) → мастеринг звука → verify_render

Раньше эти шаги были строками в задаче очереди, и вывод рендера шёл через `| grep … || true`:
упавший рендер проходил молча, мастеринг брал прошлый renders/*.mp4, и в output/ уезжал
старый ролик с пометкой «готово». Здесь каждый шаг проверяет код возврата, файл рендера
обязан быть свежим, а ролик, не прошедший проверку, в output/ не остаётся.

  .venv/bin/python scripts/render_reel.py IMG_3317                # следующая версия: v2, v3…
  .venv/bin/python scripts/render_reel.py IMG_3317 --version v2
  .venv/bin/python scripts/render_reel.py IMG_3317 --variant hormozi   # вариант для A/B →
                                                     projects/antishkola/output/IMG_3317--hormozi_v1.mp4
"""
import argparse
import re
import subprocess
import sys
import time
from pathlib import Path
import html
from html.parser import HTMLParser
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))

import host
import projects
from common import ROOT, WORK_DIR
from common import require_queue
from compose import HYPERFRAMES, STUDIO, compose, project_name
from master import master
from plan import check as plan_problems
from verify_page import verify
from workflow import parse_progress

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# из многословного вывода рендера на экран идут только итог, lint и ошибки; всё — в лог
WORTH_SHOWING = re.compile(r"rendered in|Lint:|✗|[Ee]rror|failed")


class Failed(Exception):
    """Шаг сборки не прошёл: ролик не отдаётся, сообщение — человеку."""


def render_inputs(project: Path):
    """Замкнутый набор локальных исходников страницы. Сеть отключает повторное использование."""
    page=project/"index.html"
    # Встроенный JS может назначить src позже: берём весь локальный каталог материалов,
    # а не только видимые в HTML ссылки. Прокси/рендеры не являются исходниками.
    pending=[page,*[p for p in (project/"assets").rglob("*") if p.is_file()]]
    pending.extend(p for p in project.iterdir() if p.is_file() and p.suffix in (".js",".css"))
    for name in ("hyperframes.json","package.json"):
        if (project/name).is_file():pending.append(project/name)
    files=set()
    while pending:
        path=pending.pop().resolve()
        if path in files:continue
        if not path.is_file():return None
        files.add(path)
        suffix=path.suffix.lower()
        if suffix not in (".html",".css",".js",".svg"):continue
        try:body=path.read_text(encoding="utf-8")
        except UnicodeError:return None
        references=[]
        if suffix in (".html",".svg"):
            class References(HTMLParser):
                def handle_starttag(self,tag,attrs):
                    references.extend(value for key,value in attrs if key in ("src","href","poster","xlink:href") and value)
            References(convert_charrefs=True).feed(body)
        if suffix in (".html",".css"):
            references+=re.findall(r'url\(\s*["\']?([^)"\']+)',body,re.I)
            references+=re.findall(r'@import\s+["\']([^"\']+)',body,re.I)
        if suffix==".js":
            references+=re.findall(r'\b(?:import|export)\s+(?:[^;\n]*?\sfrom\s*)?["\']([^"\']+)["\']',body)
            references+=re.findall(r'\b(?:import|fetch|require)\s*\(\s*["\']([^"\']+)["\']',body)
            if re.search(r'\b(?:import|fetch|require)\s*\(\s*(?!\s|["\'])',body):return None
        for reference in references:
            reference=html.unescape(reference.strip())
            if reference.startswith(("#","data:")):continue
            if re.match(r"^[\w+.-]+:",reference) or reference.startswith("//"):return None
            relative=unquote(reference.split("?",1)[0].split("#",1)[0])
            pending.append(path.parent/relative)
    return sorted(files)


def next_version(stem: str) -> str:
    taken = [int(m.group(1)) for p in projects.output_dir(stem.split("--")[0]).glob(f"{stem}_v*.mp4")
             if (m := re.fullmatch(rf"{re.escape(stem)}_v(\d+)\.mp4", p.name))]
    return f"v{max(taken, default=0) + 1}"


def run_logged(cmd: list, cwd: Path, log: Path) -> int:
    """Полный вывод — в лог, на экран — только важные строки."""
    with open(log, "w", encoding="utf-8") as f:
        proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                encoding="utf-8", errors="replace")
        last_progress = None
        for line in proc.stdout:
            line = ANSI.sub("", line).rstrip()
            f.write(line + "\n")
            f.flush()
            progress = parse_progress(line)
            marker = (progress["stage"], int(progress["pct"]) if progress["pct"] is not None else None) if progress else None
            if marker is not None and marker != last_progress:
                print(line, flush=True)
                last_progress = marker
            if WORTH_SHOWING.search(line):
                print(f"    {line.strip()}", flush=True)
        return proc.wait()


def render_reel(stem: str, version: str, variant: str | None = None, need_plan: bool = True,
                audio_from: Path | None = None) -> Path:
    if (WORK_DIR/stem/"revision.pending.json").exists():
        raise Failed("Предыдущая правка не закончена: продолжи revisions.py тем же JSON перед экспортом")
    name = project_name(stem, variant)
    project = STUDIO / name
    page_py = f"work/{stem}/page.{variant}.py" if variant else f"work/{stem}/page.py"
    if not (project / "index.html").exists():
        raise Failed(f"Нет страницы {project.relative_to(ROOT)}/index.html — сначала {page_py}")
    try:
        out = projects.output_dir(stem) / f"{name}_{version}.mp4"
    except projects.ProjectError as e:
        raise Failed(str(e))
    if out.exists():
        raise Failed(f"{out.relative_to(ROOT)} уже есть — отданный ролик не перезаписываю, "
                     f"возьми другую версию (--version {next_version(name)})")
    # сначала план, потом сборка (правило Валеры 13.10.2026): без годного плана ролик не считается
    if need_plan:
        import score
        problems = score.plan_problems(stem, variant, (project / "index.html").read_text(encoding="utf-8"))
        problems = plan_problems(stem) if problems is None else problems      # страница из партитуры — её план
        if problems:
            raise Failed("план не готов, рендер не запускаю (сначала план — потом сборка): "
                         + "; ".join(problems[:6]) + f". Проверка: .venv/bin/python scripts/plan.py {stem} --check")
    else:
        print("  · без плана (--no-plan): пересборка ролика, смонтированного до 13.10", flush=True)
    started = time.time()
    print(f"▶ {name} {version}", flush=True)

    compose(stem, variant=variant)
    try:
        failed = verify(name)
    except (RuntimeError, ValueError, FileNotFoundError) as e:
        raise Failed(f"страницу не удалось проверить, рендер не запускаю: {e}")
    if failed:
        raise Failed("страница с ошибками, рендер не запускаю: " + "; ".join(failed))
    import editorial_qc
    try:
        editorial_qc.check(name)
    except ValueError as e:
        raise Failed(str(e)) from e
    import audio_mix
    from workflow import read_json, identity, write_json
    page_text = (project/"index.html").read_text(encoding="utf-8")
    audio_signature = audio_mix.signature(page_text, project)
    if audio_from:
        donor = read_json(WORK_DIR/stem/"export-state"/f"{audio_from.name}.json")
        if not audio_signature or not donor or donor["file"] != identity(audio_from) or donor["audio"] != audio_signature:
            raise Failed("Сохранённый звук не подтверждён: изменились слышимые дорожки или нет записи проверки донора")

    raw = project / "renders" / f"{name}_{version}.mp4"
    raw.parent.mkdir(exist_ok=True)
    from workflow import StageCache
    cache=StageCache(WORK_DIR/stem/"render-state"/f"{name}_{version}.json")
    inputs=render_inputs(project)
    settings={"hyperframes":HYPERFRAMES,"workers":1,"strict":True}
    log = WORK_DIR / stem / (f"render_{variant}_{version}.log" if variant else f"render_{version}.log")
    print("  → рендер HyperFrames (одним воркером, машина остаётся живой)", flush=True)
    if inputs and cache.valid("capture",inputs,[raw],settings):
        print("  ✓ кадры уже собраны: страница, исходники и результат совпали; продолжаю со звука",flush=True)
    else:
        raw.unlink(missing_ok=True)             # недоказанный старый файл не сойдёт за свежий
        from workflow import identities
        before_inputs=identities(inputs) if inputs else None
        t0 = time.time()
        code = run_logged([host.tool("npx"), "--yes", HYPERFRAMES, "render", "--workers", "1", "--strict",
                           "-o", str(raw.relative_to(project))], project, log)
        if code != 0 or not raw.exists() or raw.stat().st_mtime < t0:
            tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-12:]
            raise Failed(f"рендер упал (код {code}), ролик не отдан. Полный лог: {log.relative_to(ROOT)}\n"
                         + "\n".join(f"      {line}" for line in tail))
        if inputs:
            if identities(inputs)!=before_inputs:
                raise Failed("Страница или материалы изменились во время рендера; нужно повторить сборку")
            cache.remember("capture",inputs,[raw],settings)

    try:
        print('@hf-progress {"code":"master"}', flush=True)
        if audio_from:
            audio_mix.copy_audio(raw, audio_from, out)
            from master import measure
            level = measure(out)
            stats = {"before":level,"after":level}
            print("  ✓ проверенный звук и тайминги пакетов скопированы без перекодирования", flush=True)
        else:
            stats = master(raw, out)
    except (RuntimeError, ValueError) as e:
        raise Failed(str(e))
    print(f"  → громкость {stats['before']['i']:.1f} → {stats['after']['i']:.1f} LUFS, "
          f"пики {stats['after']['tp']:.1f} dBTP", flush=True)

    print('@hf-progress {"code":"verify"}', flush=True)
    check = subprocess.run([sys.executable, str(ROOT / "scripts" / "verify_render.py"), str(out),
                            "--stem", stem])
    if check.returncode != 0:
        rejected = raw.with_name(f"{raw.stem}.rejected.mp4")
        out.replace(rejected)
        raise Failed(f"готовый ролик не прошёл проверку — убран из {out.parent.relative_to(ROOT)}/ "
                     f"в {rejected.relative_to(ROOT)}")

    spent = time.time() - started
    if audio_signature:
        write_json(WORK_DIR/stem/"export-state"/f"{out.name}.json", {"file":identity(out),"audio":audio_signature})
    print(f"✓ {out.name} за {spent // 60:.0f} мин {spent % 60:.0f} с → {out.relative_to(ROOT)}", flush=True)
    print('@hf-progress {"code":"done","pct":100}', flush=True)
    return out


def main():
    require_queue("сборка ролика")
    ap = argparse.ArgumentParser(description="Готовый ролик из проекта HyperFrames, с проверками")
    ap.add_argument("stem", help="имя ролика, например IMG_3317")
    ap.add_argument("--audio-from", type=Path, help="сохранить проверенный звук прежней версии при тех же слышимых дорожках")
    ap.add_argument("--version", help="v1, v2… (по умолчанию — следующая свободная в output/ проекта)")
    ap.add_argument("--variant", help="стиль варианта для A/B (проект studio/<имя>--<стиль>/)")
    ap.add_argument("--no-plan", action="store_true",
                    help="пересобрать ролик, смонтированный до 13.10, без плана (осознанно)")
    args = ap.parse_args()
    try:
        version = args.version or next_version(project_name(args.stem, args.variant))
    except projects.ProjectError as e:
        sys.exit(f"✗ {e}")
    if not re.fullmatch(r"v\d+", version):
        ap.error("версия пишется как v2")
    try:
        render_reel(args.stem, version, args.variant, need_plan=not args.no_plan, audio_from=args.audio_from)
    except Failed as e:
        print(f"✗ {project_name(args.stem, args.variant)} {version}: {e}", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
