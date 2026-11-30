"""Типовые правки профиля ведущего одним JSON: speed, text_fixes, shots.

Без --apply показывает изменения. С --apply запускается через очередь; незаконченную
правку продолжают тем же JSON. Старые произвольные page.py автоматически не переписываются.
"""
import argparse
import json
import subprocess
import sys
import uuid
from pathlib import Path

from common import ROOT, WORK_DIR, require_queue, ffmpeg_bin
from workflow import read_json, write_json, StageCache, FrameMap, identity
import host


def plan(stem, changes):
    if not isinstance(changes,dict):
        raise ValueError("Список правок должен быть JSON-объектом")
    w = WORK_DIR/stem
    profile = read_json(w/"editorial.json")
    if profile is None:
        raise ValueError("У ролика нет editorial.json. Сначала перенести его решения в профиль; старый page.py не меняю")
    if set(changes)-{"speed", "text_fixes", "shots"} or not changes:
        raise ValueError("Правки: speed, text_fixes и/или shots")
    if "speed" in changes:
        speed = changes["speed"]
        if isinstance(speed, bool) or not isinstance(speed, (int,float)) or not .5 <= speed <= 1.25:
            raise ValueError("Скорость речи — от 0.5 до 1.25")
        if read_json(w/"timeline.json", {}):
            raise ValueError("Есть ручной timeline.json: сначала согласовать его перенос на новую шкалу")
        pack = read_json(w/"pack.json")
        if pack:
            import projects
            if not pack.get("source") and projects.pack_of(stem) is None:
                raise ValueError("Старая виртуальная сборка: сначала явно указать исходный файл в pack.json → source")
        if pack and any(p.get("ramp") or p.get("hold") or p.get("snap") or p.get("cams") for p in pack["pieces"]):
            raise ValueError("Рамп/стоп-кадр/доля/другая камера требуют отдельного решения о времени")
        edit = read_json(w/"edit.json", {})
        if edit.get("drop") or edit.get("blooper"):
            raise ValueError("Вырезы/угары требуют отдельного переноса по исходнику")
    if "text_fixes" in changes:
        fixes = changes["text_fixes"]
        if not isinstance(fixes, dict) or any(not str(k).isdigit() or not isinstance(v,str) or not v.strip() for k,v in fixes.items()):
            raise ValueError("text_fixes — номера слов и непустой исправленный текст")
    if "shots" in changes:
        if not isinstance(changes["shots"],list) or any(not isinstance(r,dict) or not r.get("id")
                or set(r)-{"id","asset","why"} for r in changes["shots"]):
            raise ValueError("shots — список замен с id, asset и/или why")
        for row in changes["shots"]:
            if any(key in row and (not isinstance(row[key],str) or not row[key].strip()) for key in ("asset","why")):
                raise ValueError("asset и why должны быть непустыми строками")
    return {"changes": changes, "rebuild": ["pack/prep/track", "покусковой ретайм", "страница"] if "speed" in changes else ["страница"],
            "asr": False, "audio_can_be_reused": "speed" not in changes}


def remap_profile(profile, mapping):
    import copy
    out = copy.deepcopy(profile)
    for shot in out.get("shots", []):
        shot["start_frame"], shot["end_frame"] = mapping.window(shot["start_frame"], shot["end_frame"])
    return out


def retime_asset(src, dst, old_frames, new_frames):
    tmp = dst.with_name("."+dst.stem+".part.mp4")
    try:
        ff = ffmpeg_bin()
        subprocess.run([ff,"-v","error","-y","-i",str(src),"-an","-vf",
                        f"trim=end_frame={old_frames},setpts=(PTS-STARTPTS)*{new_frames}/{old_frames},fps=30,tpad=stop_mode=clone:stop_duration=0.1,trim=end_frame={new_frames},setpts=PTS-STARTPTS",
                        "-c:v",host.video_encoder(None,ff),"-b:v","16M","-threads",str(host.encoder_threads()),str(tmp)],check=True)
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def apply(stem, changes):
    require_queue("типовые правки ролика")
    w = WORK_DIR/stem
    pending = w/"revision.pending.json"
    state = read_json(pending)
    if state:
        if state["changes"] != changes:
            raise ValueError("Сначала закончить текущую правку тем же JSON; новая не подменяет её")
    else:
        plan(stem, changes)
        state = {"id": uuid.uuid4().hex[:12], "changes":changes, "profile":read_json(w/"editorial.json"),
                 "pack":read_json(w/"pack.json"), "built":read_json(w/"pack.built.json"),
                 "edit":read_json(w/"edit.json",{}), "aroll":read_json(w/"aroll.json")}
        if "speed" in changes:
            import projects,pack
            originals = pack.clips(stem) if state["pack"] else [projects.source(stem)]
            state["sources"] = {str(p):identity(p) for p in originals}
        if not state["aroll"]:
            raise ValueError("Нет исходной подготовленной версии для безопасного переноса времени")
        write_json(w/"revisions"/state["id"]/"before.json",state)
        write_json(pending,state)
    if any(identity(path)!=value for path,value in state.get("sources",{}).items()):
        raise ValueError("Исходник изменился с начала правки: продолжение остановлено, старые номера слов не переношу")
    profile = state["profile"]
    if "speed" in changes:
        import projects
        speed = changes["speed"]
        cache = StageCache(w/"revisions"/state["id"]/"stages.json")
        def stage(name, inputs, outputs, fn):
            if not cache.valid(name, inputs, outputs, changes):
                fn()
                cache.remember(name,inputs,outputs,changes)
        import copy,pack,shutil
        if state["pack"]:
            cfg=copy.deepcopy(state["pack"])
            if state["edit"].get("trim") or state["edit"].get("speed",1)!=1:
                raise ValueError("Границы/скорость сборки должны задаваться только в pack.json")
        else:
            original=projects.source(stem)
            if len(state["aroll"].get("segments",[]))!=1:
                raise ValueError("Несколько вырезов: нужен перенос по исходным сегментам")
            a,b=state["aroll"]["segments"][0]
            cfg={"source":str(original.relative_to(ROOT)),"pieces":[{"clip":original.name,"from":a,"to":b,"exact":True,"speed":speed,"why":"Тот же принятый отбор, изменение скорости"}]}
            raw=WORK_DIR/f"{stem}.words.json"
            if not raw.is_file():
                raise ValueError("Нет исходной расшифровки; правка не запускает новое ASR")
            saved=WORK_DIR/f"{stem}-source.words.json"
            cache_words=w/"pack"/f"{original.stem}.words.json"
            if not cache_words.exists():
                if not saved.exists():
                    from transcribe import check_source
                    check_source(original,WORK_DIR)
                    shutil.copy2(raw,saved)
                cache_words.parent.mkdir(parents=True,exist_ok=True)
                shutil.copy2(saved,cache_words)
            edit={k:v for k,v in state["edit"].items() if k not in {"speed","trim"}}
            write_json(w/"edit.json",edit)
        for piece in cfg["pieces"]:
            piece["speed"]=speed
        write_json(w/"pack.json",cfg)
        if any(not (w/"pack"/f"{p.stem}.words.json").is_file() for p in pack.clips(stem)):
            raise ValueError("Не хватает сохранённых исходных расшифровок; новый ASR при правке не запускается")
        source=pack.built_path(stem)
        stage("pack",[w/"pack.json",*pack.clips(stem),
                      *(w/"pack"/f"{p.stem}.words.json" for p in pack.clips(stem)),ROOT/"scripts/pack.py"],
              [source,w/"pack.built.json",WORK_DIR/f"{stem}.words.json"],lambda:pack.build(stem))
        def prep():
            args=[sys.executable,str(ROOT/"scripts/prep.py"),str(source)]
            subprocess.run(args,check=True)
            if state["edit"].get("hq"):
                subprocess.run(args+["--hq"],check=True)
        outputs=[w/"aroll.mp4",w/"aroll.json",w/"aroll.words.json"]
        if state["edit"].get("hq"):
            outputs.append(w/"aroll.hq.mp4")
        stage("prep",[source,w/"edit.json",WORK_DIR/f"{stem}.words.json",
                      *(ROOT/"scripts"/p for p in ("prep.py","render.py","look.py","cut.py","common.py","host.py"))],outputs,prep)
        stage("track",[w/"aroll.mp4",ROOT/"scripts/track.py"],[w/"aroll.faces.json",w/"aroll.camera.json"],
              lambda:subprocess.run([sys.executable,str(ROOT/"scripts/track.py"),str(w/"aroll.mp4")],check=True))
        current=read_json(w/"aroll.json")
        if state["pack"] and state["built"]:
            built=read_json(w/"pack.built.json")
            if abs(state["aroll"]["duration"]-state["built"]["duration"])>1/60 or abs(current["duration"]-built["duration"])>1/60:
                raise ValueError("prep изменил отбор сборки: требуется перенос по исходным границам")
            mapping=FrameMap.from_packs(state["built"],built)
        else:
            mapping=FrameMap([{"old":[0,round(state["aroll"]["duration"]*30)],
                               "new":[0,round(current["duration"]*30)]}])
        profile=remap_profile(profile,mapping)
        for before,after in zip(state["profile"].get("shots",[]),profile.get("shots",[])):
            target=f"revision-{state['id']}-{before['id']}.mp4"
            inputs=[w/"materials"/before["asset"]]
            outputs=[w/"materials"/target]
            stage("asset-"+before["id"],inputs,outputs,
                  lambda b=before,a=after,o=outputs[0],i=inputs[0]:retime_asset(i,o,b["end_frame"]-b["start_frame"],a["end_frame"]-a["start_frame"]))
            after["asset"]=target
        write_json(w/"revisions"/state["id"]/"time-map.json",mapping.pieces)
    if "text_fixes" in changes:
        profile["text_fixes"]={**profile.get("text_fixes",{}),**changes["text_fixes"]}
    for replacement in changes.get("shots",[]):
        matches=[s for s in profile.get("shots",[]) if s["id"]==replacement["id"]]
        if len(matches)!=1:
            raise ValueError(f"Нет единственной сцены {replacement['id']}")
        if set(replacement)-{"id","asset","why"}:
            raise ValueError("Замена вставки меняет asset/why; её время остаётся сохранённым")
        matches[0].update(replacement)
    import editorial,compose
    write_json(w/"editorial.json",profile)
    compose.compose(stem)
    editorial.build(stem)
    compose.compose(stem)
    from verify_page import verify
    import editorial_qc
    if verify(stem):
        raise ValueError("Страница после правки не прошла проверку; результаты не объявлены готовыми")
    editorial_qc.check(stem)
    if any(identity(path)!=saved for path,saved in state.get("sources",{}).items()):
        raise ValueError("Исходник изменился во время правки; экспорт заблокирован")
    write_json(w/"revisions"/state["id"]/"result.json",{"changes":changes,"asr":False,"frames":round(read_json(w/"aroll.json")["duration"]*30)})
    pending.unlink()
    print("✓ правки и страница проверены; план и короткая проба — перед финальным экспортом")


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("stem");p.add_argument("changes",type=Path);p.add_argument("--apply",action="store_true")
    a=p.parse_args()
    try:
        changes=read_json(a.changes)
        if a.apply:
            apply(a.stem,changes)
        else:
            print(json.dumps(plan(a.stem,changes),ensure_ascii=False,indent=2))
    except (ValueError,RuntimeError,OSError) as e:
        p.exit(1,f"✗ {e}\n")
