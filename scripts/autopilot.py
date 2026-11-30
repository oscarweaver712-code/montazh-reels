#!/usr/bin/env python3
"""Автопилот ролика: видео на вход → готовый ролик на выход, без длинного хода мозга (этап 3, 19.10.2026).

Мозг студии монтировал ролик одним ходом на 200–300 тыс. токенов ($2–31): сам готовил дубль, писал page.py и гонял
проверки. Здесь всё, что не требует ума, делает машина, а ИИ — два коротких хода со своей ценой:

  распознавание → события дубля (edit.json) → дубль, слежение → проект             — очередь (инвариант 2)
  нужна ли маска (matte.need: стиль, место над головой) — до аналитика, ему же в материал
  аналитик: партитура по словам дубля → страница (score.py) → verify_page          — ИИ, ~$0,4–1 за ход
  маска только по окнам «человек поверх» этой страницы (matte.py --windows page)    — очередь
  критик: лист кадров черновика → правки партитуры (окна сдвинулись — маска досчитывается) — ИИ, ~$0,6
  рендер → мастеринг → verify_render                                                — очередь

Маска — самый долгий шаг (~15 мин на минуту дубля у BiRefNet). До 22.10.2026 она считалась по всему дублю ДО
аналитика, а видна только в окнах страницы (у партитур — 0–24% ролика) или не нужна вовсе (IMG_0930: голова во весь
кадр, страница cutout=False). Теперь сначала страница, потом маска по её окнам; замер — docstring matte.py.

Готовые шаги пропускаются (файлы на месте). Чего машина решить не может (согласие на долгую маску, сорванный дубль),
автопилот называет и останавливается — громко, с тем, что сделать.

  .venv/bin/python scripts/autopilot.py IMG_3330              # до готового ролика в output/ проекта
  .venv/bin/python scripts/autopilot.py IMG_3330 --no-render  # до страницы — посмотреть в студии
  .venv/bin/python scripts/autopilot.py IMG_3330 --no-critic
  .venv/bin/python scripts/autopilot.py IMG_3330 --probe      # проба: до графики, без маски и рендера (код выхода 4)
  .venv/bin/python scripts/autopilot.py IMG_3330 --finish     # после пробы: маска и рендер по готовой партитуре, без ИИ

Проба (24.10.2026, Валера: «окно с предпросмотром… как там будут выглядеть шрифты и монтаж»): первый ролик проекта в
пачке останавливается, как только собрана страница, — шрифты, субтитры и вставки видны в живом предпросмотре студии,
а долгие маска и рендер не тратятся на то, что человек всё равно бы переделал.
"""
import argparse
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import jobqueue  # noqa: E402
import projects  # noqa: E402
from common import ROOT, WORK_DIR  # noqa: E402


class Stop(RuntimeError):
    """Автопилот дальше не может — по-русски, что сделать человеку."""


class Probe(RuntimeError):
    """Проба готова: страница собрана, дальше — по слову человека (autopilot.py --finish)."""


PROBE_EXIT = 4


def preparation_dependencies():
    # Консервативно: обновление движка/пресетов не должно выдавать прежний дубль за свежий.
    return sorted((ROOT/"scripts").glob("*.py")) + sorted((ROOT/"presets").rglob("*.json"))


def queued(name: str, steps: list, timeout_min: float = 120) -> None:
    """Задача в очередь и ждать её: тяжёлое — только через очередь, по одному процессу на машине."""
    argv = [shlex.split(s) for s in steps]
    checkpoints = []
    for step in argv:
        if len(step)<3:
            checkpoints=[];break
        script, source = Path(step[1]).name, ROOT/step[2]
        stem=source.stem
        if script=="transcribe.py":
            inputs=[source,ROOT/step[1]]
            outputs=[WORK_DIR/f"{stem}.words.json"]
        elif script=="prep.py":
            inputs=[source,ROOT/step[1],WORK_DIR/stem/"edit.json",WORK_DIR/f"{stem}.words.json"]
            outputs=[WORK_DIR/stem/"aroll.hq.mp4"] if "--hq" in step else [
                WORK_DIR/stem/"aroll.mp4",WORK_DIR/stem/"aroll.json",WORK_DIR/stem/"aroll.words.json"]
        elif script=="track.py":
            inputs=[source,ROOT/step[1]]
            outputs=[source.with_suffix(".faces.json"),source.with_suffix(".camera.json")]
        else:
            checkpoints=[];break
        actor=source.parent.name if source.stem.startswith("aroll") else source.stem
        if script!="transcribe.py":
            owner=projects.of_or_default(actor)
            inputs += preparation_dependencies()
            inputs += [p for p in (owner.home.root/"project.json", owner.root/"section.json",
                                    WORK_DIR/actor/"brief.json") if p.is_file()]
        checkpoints.append({"inputs":[str(p.relative_to(ROOT)) for p in inputs],
                            "outputs":[str(p.relative_to(ROOT)) for p in outputs]})
    jobqueue.write_job(name, argv, title=name, checkpoints=checkpoints or None)
    jobqueue.wake()
    print(f"  → очередь: {name}", flush=True)
    code = jobqueue.wait(name, timeout_min * 60)
    if code != 0:
        log = jobqueue.QUEUE / "logs" / f"{name}.log"
        tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-8:] if log.exists() else []
        raise Stop(f"шаг {name} {'упал' if code == 1 else 'не дождался'} — лог {log.relative_to(ROOT)}:\n    "
                   + "\n    ".join(tail))


def prepare(stem: str) -> None:
    """Дубль до проекта: всё, чего ещё нет. Решения о вырезах — events.py --apply (предложение в edit.json)."""
    source = projects.source(stem)
    if not source:
        raise Stop(f"исходника {stem} нет ни в одном input/ проектов")
    from workflow import read_json
    built=None
    pack_config = read_json(WORK_DIR/stem/"pack.json", {})
    if source.is_dir() or pack_config.get("source") or projects.pack_of(stem) is not None:
        import pack
        try:
            built = pack.load_built(stem)
        except pack.PackError as e:
            raise Stop(str(e)) from e
        if built and built.get("plan")==pack_config.get("pieces"):
            source = Path(built["file"])
        else:
            # Отбор новых кусков — работа режиссёра, а не механического аналитика.
            raise Stop(f"{stem} — сборка ещё не актуальна: проверить pack.json и выполнить pack.py {stem} --build; "
                       "новые куски отбирает отдельная сессия ИИ")
    project = projects.of(stem)
    # дубль, забракованный в правилах проекта («IMG_3308 — сорван, не монтировать»), не готовится зря: маска — десятки
    # минут счёта (19.10.2026: автопилот готовил IMG_3308, а аналитик потом нашёл его в п.6 правил)
    rules = project.all_rules_text()                  # проекта и раздела
    for sentence in re.split(r"(?<=[.!?])\s+", rules):
        if stem in sentence and re.search(r"не монтир|сорван|брак", sentence, re.I):
            raise Stop(f"в правилах проекта: «{' '.join(sentence.split())[:160]}» — монтаж только по просьбе")
    src = str(source.relative_to(ROOT))
    work = WORK_DIR / stem
    from workflow import StageCache
    cache = StageCache(work / "prepare-state.json")
    words_inputs = [source]
    words_outputs = [WORK_DIR / f"{stem}.words.json"]
    language = project.config.get("language", "ru")
    previous = cache.state.get("words", {}).get("inputs", {}).get(str(source.resolve()))
    if built:
        from workflow import identity
        if not built.get("file_identity") or not built.get("words_identity") or identity(source)!=built["file_identity"] or identity(words_outputs[0])!=built["words_identity"]:
            raise Stop("Старая сборка без подтверждения файла и слов: пересобери pack.py --build; новое ASR не требуется")
        words_inputs.append(work/"pack.built.json")
    elif previous:
        from workflow import identity
        if previous != identity(source):
            raise Stop("Исходник изменился после распознавания. Новому видео нужно новое имя; старые номера слов не переношу")
    if not cache.valid("words", words_inputs, words_outputs, language):
        if not built:
            queued(f"30-words-{stem}", [f"python scripts/transcribe.py {src}"])
        cache.remember("words", words_inputs, words_outputs, language)
    if not (work / "edit.json").exists():
        print("  → события дубля: events.py --apply", flush=True)
        subprocess.run([sys.executable, str(ROOT / "scripts" / "events.py"), stem, "--apply"], check=True)
    edit = json.loads((work / "edit.json").read_text(encoding="utf-8"))
    steps = []
    brief_inputs = [work/"brief.json"] if (work/"brief.json").is_file() else []
    prep_inputs = [source, work / "edit.json", *words_outputs, *brief_inputs, *preparation_dependencies()]
    config = project.config
    prep_outputs = [work / "aroll.json", work / "aroll.mp4", work/"aroll.words.json"]
    if edit.get("hq"):
        prep_outputs.append(work / "aroll.hq.mp4")
    prep_fresh = cache.valid("prep", prep_inputs, prep_outputs, config)
    if not prep_fresh:
        steps.append(f"python scripts/prep.py {src}")
    if edit.get("hq") and not prep_fresh:
        steps.append(f"python scripts/prep.py {src} --hq")
    track_inputs = [work / "aroll.mp4", *brief_inputs, *preparation_dependencies()]
    track_outputs = [work / "aroll.faces.json", work / "aroll.camera.json"]
    if not prep_fresh or not cache.valid("track", track_inputs, track_outputs, config):
        steps.append(f"python scripts/track.py work/{stem}/aroll.mp4")
    if steps:
        queued(f"20-prep-{stem}", steps)
        cache.remember("prep", prep_inputs, prep_outputs, config)
        cache.remember("track", track_inputs, track_outputs, config)


def cut_on_windows(stem: str) -> None:
    """Маска и вырезка только по окнам «человек поверх» страниц ролика — после страницы; потом compose кладёт её в проект.
    Окон нет — маска не считается, это пишется в итог. Долго (дольше пяти минут) без согласия проекта — стоп."""
    import compose
    import matte
    windows = matte.stem_windows(stem)
    aroll = WORK_DIR / stem / "aroll.mp4"
    if not windows:
        ok, why = matte.need(stem)
        matte.record_skip(aroll, why if not ok else "на странице нет окон «человек поверх»")
        print(f"  · маска не считается: {why if not ok else 'на странице нет окон «человек поверх»'}", flush=True)
        return
    info = matte.probe(aroll)
    frames = sum(b - a for a, b in matte.frame_ranges(windows, info["fps"], matte.frame_count(aroll)))
    if matte.needs_consent("birefnet", frames) and not projects.of(stem).config.get("long_matte"):
        raise Stop(f"маска по окнам {stem} — {frames} кадров, дольше пяти минут, а согласия проекта нет (project.json → "
                   f"long_matte): запусти matte.py work/{stem}/aroll.mp4 --windows page --yes сам или включи long_matte")
    queued(f"25-matte-{stem}", [f"python scripts/matte.py work/{stem}/aroll.mp4 --windows page"], timeout_min=240)
    compose.compose(stem)


def run(stem: str, critic: bool = True, render: bool = True, probe: bool = False, finish: bool = False) -> None:
    import analyst
    import compose
    import score as sc
    started = time.time()
    print(f"▶ автопилот {stem}{' — после пробы' if finish else ''}", flush=True)
    prepare(stem)
    compose.compose(stem)                                  # камера и ассеты: сплиту и словам над головой нужно лицо
    import matte
    ok, why = matte.need(stem)
    print(f"  → маска {'по окнам страницы' if ok else 'не нужна'}: {why}", flush=True)
    if finish:                                             # партитура уже принята на пробе — ИИ не зовётся
        if not sc.path_of(stem).exists():
            raise Stop(f"у {stem} нет партитуры work/{stem}/score.json — пробы не было, запусти без --finish")
        sc.build(stem)
        compose.compose(stem)                              # правки человека из монтажной (timeline.json) — поверх
        critic = False
    else:
        analyst.run(stem, None)
    if probe:
        if critic:
            analyst.critique(stem, None)
        raise Probe(f"проба {stem} готова: открой ролик в студии — шрифты, субтитры и вставки в предпросмотре; "
                    f"дальше — «Дальше» в пачке (маска и рендер без ИИ)")
    cut_on_windows(stem)                                   # до критика: на листе кадров человек поверх — настоящий
    if critic and analyst.critique(stem, None):
        cut_on_windows(stem)                               # окна сдвинулись — досчитывается только новое
    # ИИ-клипы Flow автопилот не генерирует (это браузер и бонусы подписки) — берёт только уже принятые; правило проекта
    # «ИИ-видео 1–2 на ролик» тогда не выполнено — сказать до рендера, а не молча (AGENTS.md: «чего-то не может — говорит»)
    if not any(item.get("kind") == "clip" for item in sc.load(stem).get("items") or []):
        print(f"  · ИИ-клипов Flow нет: автопилот их не делает — нужен клип, попроси в чате «оживи» про {stem}", flush=True)
    if render:
        queued(f"05-render-{stem}", [f"python scripts/render_reel.py {stem}"], timeout_min=60)
    log = WORK_DIR / stem / "analyst.jsonl"
    spent = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
    current = [e for e in spent if e.get("at", "") >= time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started))]
    known = bool(current) and all(e.get("cost") is not None for e in current)
    cost = f"${sum(e['cost'] for e in current):.2f}" if known else "точная цена CLI не сообщена"
    tokens = sum(sum((e.get("tokens") or {}).get(k) or 0 for k in ("input_tokens", "output_tokens")) for e in current)
    print(f"✓ {stem}: автопилот за {(time.time() - started) / 60:.0f} мин, GPT — {tokens:,} токенов; {cost}", flush=True)



def main():
    ap = argparse.ArgumentParser(description="Видео на вход → готовый ролик: подготовка, аналитик, критик, рендер")
    ap.add_argument("stems", nargs="+")
    ap.add_argument("--no-critic", action="store_true")
    ap.add_argument("--no-render", action="store_true", help="остановиться на странице — посмотреть в студии")
    ap.add_argument("--probe", action="store_true", help="проба: до графики, без маски и рендера (код выхода 4)")
    ap.add_argument("--finish", action="store_true", help="после пробы: маска и рендер по готовой партитуре, без ИИ")
    args = ap.parse_args()
    import analyst
    human, failed, probes = [], [], []
    for stem in args.stems:                # роликов несколько — по одному: тяжёлое всё равно одной очередью
        try:
            run(stem, critic=not args.no_critic, render=not args.no_render, probe=args.probe, finish=args.finish)
        except Probe as e:
            print(f"· {e}", flush=True)
            probes.append(stem)
        except (Stop, analyst.Skipped) as e:   # решать человеку: брак, согласие на маску
            print(f"✗ {stem}: нужен человек — {e}", flush=True)
            human.append(stem)
        except RuntimeError as e:
            print(f"✗ {stem}: {e}", flush=True)
            failed.append(stem)
    # код выхода — для студии: 0 готово, 3 нужен человек, 4 проба готова, 1 не вышло
    if failed:
        sys.exit(1)
    if human:
        sys.exit(3)
    if probes:
        sys.exit(PROBE_EXIT)


if __name__ == "__main__":
    main()
