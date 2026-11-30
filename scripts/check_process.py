"""Проверки процесса и отрицательные пробы. Используется также общей selfcheck."""
import io
import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from common import ROOT, ffmpeg_bin, require_queue
from workflow import StageCache, FrameMap, parse_progress, write_json, merge_windows


def edge_checks(tmp):
    """Лёгкие регрессии аудита: без видео, моделей и обращений к ИИ."""
    import os
    from types import SimpleNamespace
    import audio_mix,render_reel,studio_api,autopilot,projects,pack,jobqueue
    from workflow import identity
    results=[]
    def check(ok,message):results.append((bool(ok),message))
    site=tmp/"audit-site";site.mkdir()
    (site/"voice.mp4").write_bytes(b"voice")
    (site/"music.mp3").write_bytes(b"music")
    page='<video src="voice.mp4" data-has-audio="true"></video><audio src=\'music.mp3\' data-volume="1"></audio>'
    before=audio_mix.signature(page,site)
    (site/"music.mp3").write_bytes(b"other")
    check(before!=audio_mix.signature(page,site),"Дорожка в одинарных кавычках участвует в подписи звука")
    unquoted='<video src=voice.mp4 data-has-audio=true></video>'
    try:check(bool(audio_mix.signature(unquoted,site)),"Аудиоатрибуты HTML без кавычек читаются")
    except ValueError:check(False,"Аудиоатрибуты HTML без кавычек читаются")
    check(audio_mix.signature(page+'<audio id="unknown"></audio>',site) is None,"Неизвестный источник не получает неполное подтверждение звука")
    (site/"assets").mkdir();(site/"extra").mkdir()
    (site/"index.html").write_text('<video src=voice.mp4></video>')
    check((site/"voice.mp4").resolve() in render_reel.render_inputs(site),"Видео без кавычек участвует в подтверждении кадров")
    (site/"index.html").write_text('<link href="style.css">')
    (site/"style.css").write_text('@import "extra/child.css";')
    (site/"extra/child.css").write_text('body{background:url("picture.png")}')
    (site/"extra/picture.png").write_bytes(b"picture")
    inputs=render_reel.render_inputs(site)
    check(inputs is not None and {(site/"extra/child.css").resolve(),(site/"extra/picture.png").resolve()}<=set(inputs),"Вложенные CSS и их изображения входят в подтверждение кадров")
    cache=StageCache(site/"state.json");raw=site/"raw.mp4";raw.write_bytes(b"raw")
    cache.remember("capture",inputs,[raw])
    (site/"extra/child.css").write_text('body{color:red}')
    check(not cache.valid("capture",render_reel.render_inputs(site),[raw]),"Изменение вложенного CSS отменяет повтор кадров")
    (site/"extra/child.css").write_text('@import "https://example.org/remote.css";')
    check(render_reel.render_inputs(site) is None,"Внешний ресурс вложенного CSS запрещает повтор кадров")
    q=tmp/"audit-queue"
    for sub in ("done","failed","logs"):(q/sub).mkdir(parents=True)
    for sub,name,queued_at,ended_at in (("failed","10-old-created",100,400),("done","20-new-created",200,300)):
        path=q/sub/f"{name}.json";write_json(path,{"steps":[["python","test.py"]]});os.utime(path,(queued_at,queued_at))
        log=q/"logs"/f"{name}.log";log.write_text("finished");os.utime(log,(ended_at,ended_at))
    with patch.object(studio_api,"QUEUE",q),patch.object(studio_api,"CURRENT",q/"current.json"),patch.object(studio_api,"runner_alive",return_value=False):
        state=studio_api.queue_state()
        check(state["failed"][0]["at"]>state["done"][0]["at"],"Последний сбой определяется по завершению, а не по постановке в очередь")
    for name,spec in (("30-bad-steps",{"steps":None,"checkpoints":[{"inputs":[],"outputs":["out"]}]}),("31-bad-root",[])):
        write_json(q/"failed"/f"{name}.json",spec)
        try:jobqueue.retry(name,q);friendly=False
        except ValueError:friendly=True
        except (TypeError,KeyError):friendly=False
        check(friendly,"Повреждённая задача "+name+" возвращает понятный отказ")
    env=tmp/"audit-prepare";(env/"scripts").mkdir(parents=True)
    work=env/"work";w=work/"one";w.mkdir(parents=True)
    source=env/"one.mov";source.write_bytes(b"built-v1")
    original=env/"original.mov";original.write_bytes(b"original")
    write_json(w/"pack.json",{"pieces":[{"clip":"original.mov"}]})
    write_json(w/"edit.json",{"cut_pauses":False})
    words=work/"one.words.json";write_json(words,{"words":[]})
    built={"file":str(source),"size":source.stat().st_size,"plan":[{"clip":"original.mov"}],
           "file_identity":identity(source),"words_identity":identity(words),"source_identities":{"original.mov":identity(original)}}
    write_json(w/"pack.built.json",built)
    calls=[]
    def queued(name,steps):
        calls.extend(steps)
        for step in steps:
            if "prep.py" in step:
                (w/"aroll.mp4").write_bytes(source.read_bytes());write_json(w/"aroll.json",{"duration":1});write_json(w/"aroll.words.json",{"words":[]})
            if "track.py" in step:
                write_json(w/"aroll.faces.json",{"frames":[]});write_json(w/"aroll.camera.json",{})
    project=SimpleNamespace(config={"language":"ru"},all_rules_text=lambda:"")
    with patch.object(autopilot,"ROOT",env),patch.object(autopilot,"WORK_DIR",work),patch.object(autopilot,"queued",queued),patch.object(projects,"source",return_value=source),patch.object(projects,"pack_of",return_value=env/"raw"),patch.object(projects,"of",return_value=project),patch.object(pack,"ROOT",env),patch.object(pack,"WORK_DIR",work):
        autopilot.prepare("one")
        source.write_bytes(b"built-v2")
        built["file_identity"]=identity(source);write_json(w/"pack.built.json",built)
        try:autopilot.prepare("one");continued=True
        except autopilot.Stop:continued=False
        check(continued and not any("transcribe.py" in cmd for cmd in calls),"Автопилот принимает доказанную пересборку без нового ASR")
        write_json(w/"pack.json",{"source":"original.mov","pieces":[{"clip":"original.mov"}]})
        try:autopilot.prepare("one");single=True
        except autopilot.Stop:single=False
        check(single and not any("transcribe.py" in cmd for cmd in calls),"Одиночная каноническая сборка также продолжает работать без ASR")
        source.write_bytes(b"tampered")
        try:pack.load_built("one");rejected=False
        except pack.PackError:rejected=True
        check(rejected,"Подмена сборки того же размера отвергается до переноса слов")
    failed=[message for ok,message in results if not ok]
    if failed:raise AssertionError("Ошибки аудита:\n"+"\n".join(failed))
    return len(results)


def run(tmp):
    """Возвращает число проверенных утверждений; исключение означает честный провал."""
    import editorial
    import audio_mix
    import jobqueue
    import verify_render
    import host
    tests = edge_checks(tmp)
    def check(value, message):
        nonlocal tests
        assert value, message
        tests += 1
    def rejects(fn, message, expected=(ValueError,RuntimeError,AssertionError)):
        try:
            fn()
        except expected:
            check(True, message)
        else:
            raise AssertionError(message)
    client=tmp/"client";client.mkdir()
    write_json(client/"editorial.json",{"full":{"x":10},"captions":{"width":600,"size":74},"music":{"target_db":-22}})
    own={"captions":{"size":68},"concept":{"idea":"своя"},"music":{"track":"one.mp3"}}
    merged=editorial.resolve_profile(own,client)
    check(merged["captions"]=={"width":600,"size":68} and merged["full"]=={"scale":1,"x":10,"y":0} and merged["music"]["track"]=="one.mp3","Общая механика объединяется с настройками выпуска")
    merged["concept"]["idea"]="другая"
    check(own["concept"]["idea"]=="своя","Объединение не затирает решение выпуска")
    write_json(client/"editorial.json",{"concept":{"idea":"чужая"}})
    rejects(lambda:editorial.resolve_profile(own,client),"Общий профиль не подменяет идею выпуска")
    write_json(client/"editorial.json",{"music":{"track":"old.mp3"}})
    rejects(lambda:editorial.resolve_profile(own,client),"Музыка не копируется из общего шаблона")
    gains=editorial.apply_gains('<audio id="sfx-bgm" data-volume=".2"></audio><video data-has-audio="true" data-volume=".8"></video><video muted></video>',.09,1)
    check(gains.count('data-volume=')==2 and 'data-volume="0.09"' in gains and 'data-volume="1"' in gains,"Уровни заменяются без дублирования и не трогают немой видеоряд")
    rejects(lambda:editorial.apply_gains(gains,float("nan"),1),"Неконечная громкость не попадает в страницу")
    rejects(lambda:editorial.apply_gains('<audio id="sfx-bgm" data-automation="curve"></audio>',.09,1),"Статический уровень не выдаётся за изменение динамической ленты")
    adjacent={"circle_windows":[[1,3]],"editorial":{"shots":[{"start_frame":30,"end_frame":60},{"start_frame":60,"end_frame":90}]}}
    check({45,59,60,61,75}<=set(verify_render.boundary_frames({"duration":4},adjacent)),"В контрольных кадрах есть внутренний рез соседних вставок")
    old, new = [672,393,492,462,579,147], [611,357,447,420,526,134]
    rows=[]; a=b=0
    for x,y in zip(old,new):
        rows.append({"old":[a,a+x],"new":[b,b+y]});a+=x;b+=y
    fm=FrameMap(rows)
    check(fm.frame(2745)==2495 and fm.frame(672)==611 and fm.frame(1065)==968, "Стыки ×1.1")
    check(fm.frame(2598)==2361 and fm.window(2619,2679)[1]<=2495, "Финал по карте")
    rejects(lambda:FrameMap([{"old":[0,3],"new":[0,3]},{"old":[4,7],"new":[3,6]}]),"Пробел в карте должен падать")
    rejects(lambda:fm.frame(2746),"Кадр за пределами должен падать")
    check(merge_windows([[1,3],[3,5],[8,9]])==[[1,5],[8,9]],"Соседний круг непрерывен")
    check(parse_progress('@hf-progress {"code":"capture","pct":77,"done":3511,"total":3889}')["pct"]==77,"Прогресс не подменяется долей кадров")
    check(parse_progress('@hf-progress {"pct":101}') is None,"Ошибочный прогресс отвергнут")
    source=tmp/"input.txt";out=tmp/"result.txt";source.write_text("one");out.write_text("done")
    c=StageCache(tmp/"state.json");c.remember("one",[source],[out])
    check(c.valid("one",[source],[out]),"Готовый этап используется")
    source.write_text("two")
    check(not c.valid("one",[source],[out]),"Изменённый вход инвалидирует этап")
    source.write_text("one");out.write_text("bad!")
    check(not c.valid("one",[source],[out]),"Изменённый результат инвалидирует этап")
    write_json(tmp/"bad-state.json",["не объект"])
    rejects(lambda:StageCache(tmp/"bad-state.json"),"Неверный тип журнала этапов даёт понятный отказ")
    import render_reel
    site=tmp/"site";(site/"assets").mkdir(parents=True)
    (site/"index.html").write_text('<link href="style.css">')
    (site/"style.css").write_text('body{}')
    (site/"assets/dynamic.png").write_bytes(b"image")
    inputs=render_reel.render_inputs(site)
    check((site/"assets/dynamic.png").resolve() in inputs and (site/"style.css").resolve() in inputs,"Повтор рендера учитывает отложенные материалы и CSS")
    (site/"index.html").write_text('<link href="https://example.org/style.css">')
    check(render_reel.render_inputs(site) is None,"Внешний CSS отключает повторное использование кадров")
    # Настоящий повтор двух команд: успешно завершённая первая команда не выполняется второй раз.
    q=tmp/"queue";q.mkdir(); script=tmp/"step.py"
    script.write_text("from pathlib import Path\nimport sys\np=Path(sys.argv[1]);p.write_text(p.read_text()+'x' if p.exists() else 'x')\n")
    first,second=tmp/"first.txt",tmp/"second.txt"
    spec={"steps":[["python",str(script),str(first)],["python",str(script),str(second)]],
          "checkpoints":[{"inputs":[str(source),str(script)],"outputs":[str(first)]},
                         {"inputs":[str(first),str(script)],"outputs":[str(second)]}]}
    job=q/"20-test.json";write_json(job,spec)
    def execute():
        with (q/"test.log").open("w",encoding="utf-8") as log:
            return jobqueue.run_job(job,log)
    with patch.object(jobqueue,"ROOT",tmp),patch.object(jobqueue,"TIMINGS",tmp/"timings.jsonl"):
        check(execute()==0,"Первый прогон задачи")
        check(execute()==0 and first.read_text()=="x" and second.read_text()=="x","Повтор пропускает только доказанные этапы")
        first.write_text("broken")
        check(execute()==0 and first.read_text()=="brokenx" and second.read_text()=="xx","Повреждение результата заново запускает цепочку")
        (q/"checkpoints"/"20-test.json").write_text("{broken")
        check(execute()==2,"Повреждённый журнал этапов не роняет обработчик очереди")
    fail_script=tmp/"fail-once.py"
    fail_script.write_text("from pathlib import Path\nimport sys\nflag=Path(sys.argv[1]);out=Path(sys.argv[2])\nif not flag.exists():\n flag.write_text('failed');sys.exit(3)\nout.write_text('done')\n")
    before_fail,after_fail=tmp/"before-fail.txt",tmp/"after-fail.txt"
    fail_job=q/"21-resume.json"
    write_json(fail_job,{"steps":[["python",str(script),str(before_fail)],["python",str(fail_script),str(tmp/"flag"),str(after_fail)]],
                        "checkpoints":[{"inputs":[str(script)],"outputs":[str(before_fail)]},
                                       {"inputs":[str(before_fail),str(fail_script)],"outputs":[str(after_fail)]}]})
    with patch.object(jobqueue,"ROOT",tmp),patch.object(jobqueue,"TIMINGS",tmp/"timings.jsonl"):
        with (q/"fail.log").open("w") as log:code=jobqueue.run_job(fail_job,log)
        check(code==3 and before_fail.read_text()=="x" and not after_fail.exists(),"Сбой второго шага сохраняет первый")
        with (q/"fail.log").open("w") as log:code=jobqueue.run_job(fail_job,log)
        check(code==0 and before_fail.read_text()=="x" and after_fail.read_text()=="done","После сбоя первый шаг не выполняется повторно")
    # Настоящий отрицательный пример: один чёрный край на кадре 5, между секундными замерами.
    ff=ffmpeg_bin()
    base=tmp/"base.mp4";bad=tmp/"bad.mp4"
    for dest,flt in [(base,"null"),(bad,"drawbox=x=0:y=0:w=6:h=ih:color=black:t=fill:enable='eq(n,5)'")]:
        subprocess.run([ff,"-v","error","-y","-f","lavfi","-i","color=c=gray:s=128x224:r=30:d=1",
                        "-f","lavfi","-i","sine=frequency=440:sample_rate=48000:duration=1","-vf",flt,
                        "-c:v",host.video_encoder(None,ff),"-b:v","2M","-threads",str(host.encoder_threads()),
                        "-c:a","aac",str(dest)],check=True)
    edges=verify_render.verify_edges(base,128,224,30,[])
    check(all(r["frames"]==30 and not r["holes"] for r in edges.values()),"Все 30 кадров проверены")
    edges=verify_render.verify_edges(bad,128,224,30,[])
    check(edges["лево"]["holes"]==1 and edges["лево"]["first_frames"]==[5],"Пойман однокадровый дефект")
    check(not verify_render.verify_edges(bad,128,224,30,[[5/30,6/30]])["лево"]["holes"],"Явное чёрное окно допускает только свой кадр")
    result=tmp/"copied.mp4";audio_mix.copy_audio(bad,base,result)
    check(audio_mix.stream_hash(result)==audio_mix.stream_hash(base) and audio_mix.packet_hash(result)==audio_mix.packet_hash(base),"AAC и синхронизация побайтно сохранены")
    check(audio_mix.stream_hash(result,"v")==audio_mix.stream_hash(bad,"v"),"Видеопоток не перекодирован")
    page=f'<video src="{base}" data-has-audio="true" data-volume="1"></video><video src="stock.mp4" muted></video>'
    sig=audio_mix.signature(page,tmp)
    check(sig==audio_mix.signature(page.replace("stock.mp4","different.mp4"),tmp),"Вставки не меняют подпись звука")
    check(sig!=audio_mix.signature(page.replace('data-volume="1"','data-volume=".5"'),tmp),"Громкость меняет подпись звука")
    rejects(lambda:editorial.validate({"shots":[{"id":"x","asset":"a","start_frame":1,"end_frame":5,"why":""}]},30),"Вставка без смысла отвергнута")
    rejects(lambda:editorial.validate({"shots":[{"id":"x","asset":"a","start_frame":1,"end_frame":31,"why":"x"}]},30),"Вставка за роликом отвергнута")
    js=editorial.circle_js([[540,500]]*30,[[1,3],[5,6]],30,[270,420],.32,{"scale":1,"x":0,"y":0})
    check("(1/30)" in js and "(3/30)" in js,"Переходы не округлены до миллисекунд")
    font=ROOT/"presets/fonts/Unbounded-ExtraBold.ttf"
    chunks=[{"text":"ПРОВЕРКА","t0":0,"t1":1}]
    layout=editorial.caption_layout(chunks,font,[],[],{"scale":1,"y":0},{})
    check(layout[0]["y"]==1205,"Титр подгоняется файловым шрифтом")
    rejects(lambda:editorial.caption_layout(chunks,font,[[.1,0,0,1080,1500]],[],{"scale":1,"y":0},{}),"Титр на лице должен требовать другой план")
    rejects(lambda:editorial.caption_layout([{"text":"Я"*1000,"t0":0,"t1":1}],font,[],[],{"scale":1,"y":0},{}),"Непомещающийся текст не уменьшается бесконечно")
    # Независимая проверка реального DOM: новая механика круга и испорченный сдвиг.
    from types import SimpleNamespace
    import editorial_qc
    import verify_page
    w=tmp/"work"/"presenter";(w/"materials").mkdir(parents=True)
    (w/"materials"/"test.mp4").write_bytes(base.read_bytes())
    write_json(w/"aroll.faces.json",{"fps":30,"frames":[[540,500,200,200]]*30})
    write_json(w/"aroll.json",{"duration":1,"fps":30})
    parts={k:[] for k in ["behind","front","js","css"]}
    m=SimpleNamespace(stem="presenter",width=1080,height=1920,duration=1,
                      tk=SimpleNamespace(captions={}),design=SimpleNamespace(colors={"accent":"#ff0000","text":"#ffffff"}))
    for k in parts:
        setattr(m,k,parts[k].append)
    profile={"shots":[{"id":"test","asset":"test.mp4","start_frame":1,"end_frame":4,"why":"тест"}]}
    with patch.object(editorial,"WORK_DIR",tmp/"work"):
        director=editorial.configure(m,profile)
    write_json(w/"director.json",director)
    page=tmp/"presenter.html"
    text='<html><head><script src="'+(ROOT/"studio/_vendor/gsap.min.js").as_uri()+'"></script><style>body{margin:0}'+''.join(parts["css"])+'</style></head><body><div id="root" data-duration="1"><div id="portrait-window"><div id="stage"></div></div><div id="behind">'+''.join(parts["behind"])+'</div><div id="front">'+''.join(parts["front"])+'</div><div id="caps"></div></div><script>window.CAMERA='+json.dumps([[0,0,1]]*30)+';const tl=gsap.timeline({paused:true});window.__timelines={main:tl};'+''.join(parts["js"])+'</script></body></html>'
    page.write_text(text)
    faces=[[k/30,440,400,640,600] for k in range(30)]
    with patch.object(editorial_qc,"WORK_DIR",tmp/"work"),patch.object(verify_page,"face_track",return_value=faces):
        result=editorial_qc.check("presenter",page)
        check(result["circleFrames"]==3 and result["maxCenter"]<.1,"Настоящий браузер подтвердил центр на каждом кадре")
        page.write_text(text.replace("return [270-0.32","return [370-0.32"))
        rejects(lambda:editorial_qc.check("presenter",page),"Браузер обязан поймать смещённое лицо")
        page.write_text(text.replace("</style>","#stage{opacity:0}</style>"))
        rejects(lambda:editorial_qc.check("presenter",page),"Скрытый ведущий не считается видимым лицом")
    import preview
    media='<div id="root" data-duration="10"><video id="early" data-start="1" data-duration="5"></video><video id="future" data-start="5" data-duration="2"></video></div></body>'
    clipped_media=preview.clipped_page(media,2)
    check('id="future"' not in clipped_media and 'id="early" data-start="1" data-duration="1.0"' in clipped_media,"Будущая вставка удаляется до статического компилятора, пересекающая границу обрезается")
    points=[[540+2*k,500] for k in range(120)]
    script="window.CAMERA="+json.dumps([[0,0,1]]*120)+";const tl=gsap.timeline({paused:true});window.__timelines={main:tl};"
    script+=editorial.circle_js(points,[[30,90]],30,[270,420],.32,{"scale":1,"x":0,"y":0})
    moving=text.split("<script>window.CAMERA=")[0].replace('data-duration="1"','data-duration="4"')+"<script>"+script+"</script></body></html>"
    write_json(w/"aroll.json",{"duration":4,"fps":30})
    write_json(w/"director.json",{"circle_windows":[[1,3]],"circle_geometry":{"center":[270,420]}})
    faces=[[k/30,440+2*k,400,640+2*k,600] for k in range(120)]
    clipped=preview.clipped_page(moving,2)
    with patch.object(editorial_qc,"WORK_DIR",tmp/"work"),patch.object(verify_page,"face_track",return_value=faces):
        page.write_text(clipped)
        result=editorial_qc.check("presenter",page,frames=60)
        check(result["maxCenter"]<.1,"Короткая проба сохраняет скорость движения лица")
        broken=clipped.replace("</body>","<script>for(const child of previewTimeline.getChildren(false,true,true)){if(child.startTime()<previewEnd&&child.endTime()>previewEnd)child.duration(previewEnd-child.startTime());}</script></body>")
        page.write_text(broken)
        rejects(lambda:editorial_qc.check("presenter",page,frames=60),"Ускоренный из-за обрезки трек лица должен провалить пробу")
        write_json(w/"director.json",{"circle_windows":[[3,4]],"circle_geometry":{"center":[270,420]}})
        page.write_text(clipped)
        check(editorial_qc.check("presenter",page,frames=30)["circleFrames"]==0,"Проба до начала видеоряда не требует круг раньше времени")
    # Статическая подложка: проверяем по настоящему звуку, а не только расчёту.
    speech,music,mixed=tmp/"speech.wav",tmp/"music.wav",tmp/"mixed.wav"
    subprocess.run([ff,"-v","error","-y","-f","lavfi","-i","sine=frequency=440:sample_rate=8000:duration=6",
                    "-af","volume='if(between(t,1,2)+between(t,4,5),1,0.00001)':eval=frame",str(speech)],check=True)
    subprocess.run([ff,"-v","error","-y","-f","lavfi","-i","sine=frequency=200:sample_rate=8000:duration=6",str(music)],check=True)
    mix=audio_mix.calibrate(speech,music,6,fade=0)
    subprocess.run([ff,"-v","error","-y","-i",str(speech),"-i",str(music),"-filter_complex",
                    f"[1:a]volume={mix['gain']}[m];[0:a][m]amix=inputs=2:normalize=0[a]","-map","[a]",str(mixed)],check=True)
    import numpy as np
    s=np.array(audio_mix.levels(speech));f=np.array(audio_mix.levels(mixed));n=min(len(s),len(f));s=s[:n];f=f[:n]
    active=s>np.percentile(s,60);quiet=s<np.median(s[active])-30
    check(abs(float(np.median(f[quiet])-np.median(f[active]))+22)<.5,"Подложка на настоящем миксе около −22 дБ")
    rejects(lambda:audio_mix.calibrate(speech,music,6,target=0),"Слишком громкая музыка не допускается")
    # Правка данных и отсутствие случайного нового ASR.
    import revisions
    manifest={"concept":{"idea":"тест"},"shots":[{"id":"one","asset":"test.mp4","start_frame":672,"end_frame":1065,"why":"смысл"}]}
    write_json(w/"editorial.json",manifest)
    with patch.object(revisions,"WORK_DIR",tmp/"work"):
        changes=revisions.plan("presenter",{"text_fixes":{"1":"слово"}})
        check(changes["asr"] is False and changes["rebuild"]==["страница"],"Исправление слова не требует ASR/подготовки")
        write_json(w/"timeline.json",{"layers":[{"id":"manual"}]})
        rejects(lambda:revisions.plan("presenter",{"speed":1.1}),"Ручной таймлайн защищён от смены скорости")
    mapped=revisions.remap_profile(manifest,fm)
    check(mapped["shots"][0]["start_frame"]==611 and manifest["shots"][0]["start_frame"]==672,"Пересчёт профиля не изменяет сохранённую основу")
    # Фактические входы/результаты подготовки: правка слова не вызывает новое ASR.
    import autopilot,projects
    env=tmp/"prepare";(env/"scripts").mkdir(parents=True);work=env/"work";(work/"one").mkdir(parents=True)
    for name in ("prep.py","render.py","look.py","cut.py","common.py","host.py","track.py"):
        (env/"scripts"/name).write_text("engine")
    original=env/"one.mov";original.write_bytes(b"original")
    write_json(work/"one/edit.json",{"cut_pauses":False})
    calls=[]
    project=SimpleNamespace(config={"language":"ru"},all_rules_text=lambda:"")
    def queued(name,steps):
        calls.append(steps)
        for step in steps:
            if "transcribe.py" in step:write_json(work/"one.words.json",{"words":[]})
            if "prep.py" in step:
                (work/"one/aroll.mp4").write_bytes(b"video")
                write_json(work/"one/aroll.json",{"duration":1})
                write_json(work/"one/aroll.words.json",{"words":[]})
            if "track.py" in step:
                write_json(work/"one/aroll.faces.json",{"frames":[]})
                write_json(work/"one/aroll.camera.json",{})
    with patch.object(autopilot,"ROOT",env),patch.object(autopilot,"WORK_DIR",work),patch.object(autopilot,"queued",queued),patch.object(projects,"source",return_value=original),patch.object(projects,"of",return_value=project):
        autopilot.prepare("one");autopilot.prepare("one")
        check(len(calls)==2,"Актуальная подготовка не повторяется")
        write_json(work/"one/director.json",{"text_fixes":{"0":"текст"}});autopilot.prepare("one")
        check(len(calls)==2,"Правка титра не запускает подготовку")
        write_json(work/"one/edit.json",{"cut_pauses":False,"trim":[0,.9]});autopilot.prepare("one")
        check(len(calls)==3 and all("transcribe.py" not in cmd for cmd in calls[-1]),"Изменение монтажа пересчитывает подготовку без ASR")
        (work/"one/aroll.words.json").unlink();autopilot.prepare("one")
        check(len(calls)==4,"Пропавшие слова дубля не считаются готовым этапом")
        original.write_bytes(b"changed!")
        rejects(lambda:autopilot.prepare("one"),"Подмена исходника не получает чужие слова")
    import pack
    with patch.object(pack,"ROOT",env),patch.object(pack,"WORK_DIR",work):
        write_json(work/"one/pack.json",{"source":"one.mov","pieces":[]})
        check(pack.single_source("one")==original.resolve() and pack.built_path("one")!=original,"Одиночная сборка сохраняет оригинал")
        target=pack.built_path("one");target.write_bytes(b"generated")
        write_json(work/"one/pack.json",{"source":str(target),"pieces":[]})
        rejects(lambda:pack.single_source("one"),"Сборка не может быть своим источником",pack.PackError)
    import stock
    stock_dir=tmp/"stock";stock_dir.mkdir();(stock_dir/"test.mp4").write_bytes(b"source")
    material=tmp/"work"/"stocktest"/"materials"/"broll-test.mp4";material.parent.mkdir(parents=True)
    material.write_bytes(b"original")
    def fail_encode(argv,**kw):
        Path(argv[-1]).write_bytes(b"partial")
        raise subprocess.CalledProcessError(1,argv)
    with patch.object(stock,"WORK_DIR",tmp/"work"),patch.object(stock,"folder",return_value=stock_dir),patch.object(stock,"probe",return_value={"width":2160,"height":3840,"duration":2}),patch.object(stock.subprocess,"run",side_effect=fail_encode):
        try:stock.fit("stocktest","test",0,1,.5)
        except stock.StockError:pass
    check(material.read_bytes()==b"original" and not list(material.parent.glob(".*.part.mp4")),"Сбой кропа сохраняет прежний материал и убирает временное")
    from fastapi.testclient import TestClient
    import studio_api
    from server import app,TOKEN
    (env/"studio/one").mkdir(parents=True);(env/"studio/one/index.html").write_text("page")
    seen=[]
    with patch.object(studio_api,"ROOT",env),patch.object(studio_api,"_busy",return_value=False),patch.object(studio_api,"enqueue",side_effect=lambda name,steps,**kw:seen.append(steps) or name),patch.object(studio_api,"queue_state",return_value={"current":None,"pending":[],"done":[],"failed":[],"alive":True}),TestClient(app,base_url="http://127.0.0.1:8765") as client:
        denied=client.post("/api/studio/preview/one")
        accepted=client.post("/api/studio/preview/one",headers={"X-Studio-Token":TOKEN})
        check(denied.status_code==403 and accepted.status_code==200,"Новая проба сохраняет защиту студии")
        check(seen==[[["python","scripts/preview.py","one"]]],"Проба запускается только через очередь")
    print(f"✓ улучшения процесса: {tests} проверок, включая отрицательные пробы")
    return tests


if __name__=="__main__":
    require_queue("проверки процесса с настоящим видео")
    with tempfile.TemporaryDirectory(prefix="reels_process_") as folder:
        run(Path(folder))
