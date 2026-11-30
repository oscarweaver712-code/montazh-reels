"""Покадровая проверка живого круга и титров до экспорта, без копирования скрипта выпуска."""
import json
from pathlib import Path

from common import ROOT, WORK_DIR
from workflow import read_json, write_json

CHECK = r"""(()=>{
const tl=window.__timelines.main, cfg=CONFIG, errors=[];
const faces=new Map(window.__HF_CHECK.faces.map(([t,...b])=>[Math.round(t*30),b]));
const stage=document.getElementById('stage'), caps=[...document.querySelectorAll('#caps .cap')];
const visible=el=>{for(let n=el;n&&n!==document.body;n=n.parentElement)if(+getComputedStyle(n).opacity<.5||getComputedStyle(n).display==='none')return false;return true;};
let circleFrames=0,captionFrames=0,maxCenter=0;
for(let k=0;k<cfg.frames;k++){
 tl.totalTime(0,false);tl.totalTime(k/30,false);
 const box=faces.get(k), matrix=stage?new DOMMatrixReadOnly(getComputedStyle(stage).transform):new DOMMatrixReadOnly();
 const inCircle=cfg.windows.some(([a,b])=>Math.round(a*30)<=k&&k<Math.round(b*30));
 if(inCircle){
  if(!stage||!box||!visible(stage)){if(errors.length<20)errors.push([k,'нет видимого ведущего или трека']);continue;}
  circleFrames++;
  const c=matrix.transformPoint({x:(box[0]+box[2])/2,y:(box[1]+box[3])/2});
  const d=Math.max(Math.abs(c.x-cfg.center[0]),Math.abs(c.y-cfg.center[1]));
  maxCenter=Math.max(maxCenter,d);
  if(d>4&&errors.length<20)errors.push([k,'центр круга',d]);
 }
 for(const el of caps){
  if(+getComputedStyle(el).opacity<.5)continue;captionFrames++;
  const r=el.getBoundingClientRect();
  const lines=new Set([...el.querySelectorAll('.w')].map(s=>Math.round(s.getBoundingClientRect().top)));
  if((Math.abs((r.left+r.right)/2-540)>.3||lines.size>2||r.bottom>cfg.bottom||r.top<cfg.top)&&errors.length<20)errors.push([k,'геометрия титра']);
  if(box){
   const a=matrix.transformPoint({x:box[0],y:box[1]}),b=matrix.transformPoint({x:box[2],y:box[3]});
   if(r.right>a.x&&r.left<b.x&&Math.max(a.y-r.bottom,r.top-b.y)<16&&errors.length<20)errors.push([k,'титр перекрыл лицо']);
  }
 }
}
const p=document.createElement('pre');p.id='hf-check';p.textContent=JSON.stringify({errors,circleFrames,captionFrames,maxCenter});document.body.replaceChildren(p);
})();"""


def check(stem, page_path=None, frames=None):
    import verify_page as v
    base, _, variant = stem.partition("--")
    director = read_json(WORK_DIR / base / (f"director.{variant}.json" if variant else "director.json"), {})
    if not director.get("circle_windows") and not director.get("editorial"):
        return None
    meta = read_json(WORK_DIR / base / "aroll.json")
    cfg = (director.get("editorial") or {}).get("captions", {})
    maximum=round(meta["duration"]*30)
    if frames is not None and (type(frames) is not int or not 0<frames<=maximum):
        raise ValueError("Число проверяемых кадров пробы вне исходной шкалы")
    config = {"frames": maximum if frames is None else frames, "windows": director.get("circle_windows", []),
              "center": director.get("circle_geometry", {}).get("center", [270, 420]),
              "top": cfg.get("safe_top", 260), "bottom": cfg.get("bottom", 1372)}
    page = Path(page_path or ROOT / "studio" / stem / "index.html")
    result = v.run_timeline(page, faces=v.face_track(page.parent, step=1/30),
                            check_js=CHECK.replace("CONFIG", json.dumps(config)))
    expects_circle=any(round(a*30)<config["frames"] and round(b*30)>0 for a,b in config["windows"])
    if result["errors"] or (expects_circle and not result["circleFrames"]):
        raise ValueError("Проверка ведущего: " + json.dumps(result, ensure_ascii=False))
    write_json(WORK_DIR / base / "editorial-qc.json", result)
    print(f"✓ ведущий: {result['circleFrames']} кадров круга, {result['captionFrames']} кадров титров, центр ≤{result['maxCenter']:.3f}px")
    return result
