"""Loopback-only raid configuration editor and read-only diagnostics."""

import base64
import json
import mimetypes
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from .box_db import classify_bbc_slots
from .chaldea_bridge import ChaldeaCatalog, load_comps_from_dir
from .config import (
    DEFAULT_PATH,
    ROOT,
    atomic_json,
    config_from_dict,
    load_config,
    original_bbc_dir,
    read_json,
)
from .patrol import LAB, load_box, preflight_report, quota_summary, rank_report

LIMIT = 15 * 1024 * 1024
IMAGES = {".png", ".jpg", ".jpeg", ".webp"}


def _preview(data):
    def slot(i):
        return type(i) is int and 0 <= i < 6

    if not (
        isinstance(data, dict)
        and slot(data.get("assistIdx"))
        and isinstance(data.get("usedServant"), list)
        and all(slot(i) for i in data["usedServant"])
        and type(data.get("NPlevel")) is int
    ):
        raise ValueError("BBC 脚本需要有效的 assistIdx、usedServant 和 NPlevel")
    return dict(slots=classify_bbc_slots(data), master_equip=data.get("master_equip"))


def _path(file):
    return (file.relative_to(ROOT) if file.is_relative_to(ROOT) else file).as_posix()


def _directory(cfg):
    folder = cfg.runtime / "blueprints"
    if (
        folder.is_symlink()
        or folder.is_junction()
        or folder.resolve().parent != cfg.runtime.resolve()
    ):
        raise ValueError("蓝图目录无效")
    return folder


def _files(folder, pattern):
    for file in sorted(folder.glob(pattern)):
        if (
            not file.is_symlink()
            and file.is_file()
            and file.resolve().parent == folder.resolve()
        ):
            yield file


def _library(cfg):
    folder = _directory(cfg)
    settings = ROOT / cfg.bbc_settings_dir
    if settings.is_relative_to(original_bbc_dir(cfg)):
        lab_settings = LAB / "settings"
        if lab_settings.is_dir():
            settings = lab_settings
    scripts = {}
    for file in [
        ROOT / "测试1.json",
        *_files(settings, "*.json"),
        *_files(folder, "*.json"),
    ]:
        try:
            scripts[_path(file)] = _preview(read_json(file))
        except (ValueError, TypeError, OSError, RecursionError):
            continue
    return scripts


def _images(cfg):
    return {
        _path(p): p
        for p in [*_files(ROOT, "测试*.png"), *_files(_directory(cfg), "*")]
        if p.suffix.lower() in IMAGES
    }


def _upload(cfg, body):
    kind, name = body["kind"], body["filename"]
    if (
        not isinstance(name, str)
        or not re.fullmatch(r"[\w() .\-]{1,150}", name)
        or ".." in name
    ):
        raise ValueError("文件名仅支持文字、数字、空格、括号、下划线、点和短横线")
    ext = Path(name).suffix.lower()
    if not (
        (kind == "script" and ext == ".json") or (kind == "image" and ext in IMAGES)
    ):
        raise ValueError("不支持的文件格式")
    data = base64.b64decode(body["content_b64"], validate=True)
    if not 0 < len(data) <= LIMIT:
        raise ValueError("文件为空或超过 15 MB")
    result = {}
    if kind == "script":
        result = _preview(json.loads(data.decode("utf-8-sig")))
    elif not (
        data.startswith(
            {".png": b"\x89PNG\r\n\x1a\n", ".webp": b"RIFF"}.get(ext, b"\xff\xd8\xff")
        )
        and (ext != ".webp" or data[8:12] == b"WEBP")
    ):
        raise ValueError("图片内容与扩展名不符")
    folder = _directory(cfg)
    folder.mkdir(parents=True, exist_ok=True)
    file = folder / f"{uuid4().hex[:12]}-{Path(name).stem.strip()}{ext}"
    with file.open("xb") as stream:
        stream.write(data)
    return dict(path=_path(file), **result)


def match_comps(cfg, pillar="", source=None):
    db = load_box(cfg)
    scripts = _library(cfg)
    local = ROOT / cfg.chaldea_comps_dir
    sources = {name: ROOT / name for name in scripts}
    sources.update({_path(p): p for p in _files(local, "*.json")})
    if source and source not in sources and source != _path(local):
        raise ValueError("请选择本地作业库中的文件")
    paths = [sources[source]] if source in sources else sources.values()
    if source == _path(local):
        paths = _files(local, "*.json")
    catalog = ChaldeaCatalog(box_db=db)
    comps = {}
    for path in paths:
        for comp in load_comps_from_dir(path, db, catalog):
            comps.setdefault(comp.comp_id, comp)
    return rank_report(cfg, db, list(comps.values()), pillar or "")


def _state(path, cfg):
    db = load_box(cfg)
    servants = []
    for sid, row in db.servant_info.items():
        alias = row.get("other_name")
        if isinstance(alias, list):
            alias = " / ".join(map(str, alias))
        servants.append(
            {
                "svt_id": sid,
                "name": row["name"],
                "alias": alias or row["name"],
                "star": row.get("star"),
                "class": row.get("class"),
            }
        )
    scripts = _library(cfg)
    return dict(
        config_path=str(path),
        config=read_json(path),
        scripts=list(scripts),
        previews=scripts,
        images=list(_images(cfg)),
        servants=servants,
        assets=[
            _path(p)
            for p in _files(_directory(cfg), "*")
            if p.suffix.lower() in IMAGES | {".json"}
        ],
        preflight=preflight_report(path, db=db),
    )


def _save(path, raw):
    cfg = config_from_dict(raw)
    old = read_json(path)

    # The browser may edit raid data, never executables, homes or filesystem roots.
    def locked(data):
        return {k: v for k, v in data.items() if k not in ("pillars", "bond_policy")}

    if locked(old) != locked(raw):
        raise ValueError("仅允许修改柱子与羁绊策略，红线和系统设置已锁定")
    scripts, images = _library(cfg), _images(cfg)
    for pillar in cfg.pillars:
        for row in [pillar, *pillar.get("presets", []), *pillar.get("blueprints", [])]:
            if isinstance(row, str):
                row = {"script": row}
            if row.get("script") and row["script"] not in scripts:
                raise ValueError("脚本不在本地 BBC 作业库")
            if row.get("image") and row["image"] not in images:
                raise ValueError("图片不在蓝图库")
    atomic_json(path, raw)
    return {"ok": True}


def create_ui_server(config_path=DEFAULT_PATH, *, host="127.0.0.1", port=8765):
    if host != "127.0.0.1":
        raise ValueError("仅允许 127.0.0.1")
    path = Path(config_path).resolve()
    load_config(path)
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def reply(
            self, data, status=200, content_type="application/json; charset=utf-8"
        ):
            if not isinstance(data, bytes):
                data = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
            )
            self.end_headers()
            self.wfile.write(data)

        def dispatch(self):
            authority = f"127.0.0.1:{self.server.server_port}"
            if (
                self.headers.get("Host") != authority
                or self.headers.get("Origin", "http://" + authority)
                != "http://" + authority
            ):
                return self.reply({"error": "仅允许本机同源请求"}, 403)
            route = unquote(urlsplit(self.path).path)
            cfg = load_config(path)
            if self.command == "GET":
                if route == "/":
                    return self.reply(HTML.encode(), 200, "text/html; charset=utf-8")
                if route == "/api/state":
                    return self.reply(_state(path, cfg))
                if route.startswith("/assets/"):
                    file = _images(cfg).get(route[len("/assets/") :])
                    if file:
                        return self.reply(
                            file.read_bytes(),
                            200,
                            mimetypes.guess_type(file.name)[0] or "image/webp",
                        )
            else:
                length = int(self.headers.get("Content-Length", 0))
                if length < 0 or length > (
                    LIMIT * 4 // 3 + 4096 if route == "/api/upload" else 2**20
                ):
                    return self.reply({"error": "请求过大，文件上限 15 MB"}, 413)
                if length and self.headers.get_content_type() != "application/json":
                    return self.reply({"error": "需要 JSON"}, 415)
                body = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("需要 JSON 对象")
                if route == "/api/config":
                    with lock:
                        result = _save(path, body.get("config", body))
                    return self.reply(result)
                if route == "/api/upload":
                    return self.reply(_upload(cfg, body))
                if route == "/api/preflight":
                    return self.reply(preflight_report(path))
                if route == "/api/match-comps":
                    return self.reply(
                        match_comps(cfg, body.get("pillar"), body.get("source"))
                    )
                if route == "/api/workspaces":
                    return self.reply(quota_summary(cfg, refresh=True))
            self.reply({"error": "未找到资源"}, 404)

        def do_GET(self):
            try:
                self.dispatch()
            except (
                ValueError,
                KeyError,
                TypeError,
                AttributeError,
                RecursionError,
                OverflowError,
            ) as exc:
                self.reply({"error": str(exc)[:200]}, 400)
            except OSError:
                self.reply({"error": "无法读写本地文件"}, 500)

        do_POST = do_GET

    return ThreadingHTTPServer((host, port), Handler)


HTML = r"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>FGO Guardian · 讨伐准备</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#0c1018;color:#eef3fa;font:15px/1.6 "Segoe UI","Microsoft YaHei",sans-serif;color-scheme:dark}
main{width:min(1180px,94%);margin:32px auto 100px}header,.row,nav,.tags{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
header{justify-content:space-between}h1,h2,h3,p{margin:0}h1{font-size:28px;letter-spacing:-.5px}h2{font-size:19px}h3{font-size:16px}
small,.muted{color:#9baec6;overflow-wrap:anywhere}b{color:#72e0c1}small{font-size:13px}
button,input,select,textarea{font:inherit;color:inherit;border:1px solid #324159;border-radius:8px;padding:8px 12px;background:#111925;min-width:0;max-width:100%}
button,.drop,label{cursor:pointer}button{background:#202c40;font-weight:600}button:hover,.drop:hover,.over{border-color:#72e0c1;color:#72e0c1}
button:disabled{opacity:.45;cursor:default}.primary,.primary:hover{background:#79e4c6;color:#0a2a29}.danger{color:#ffacac;background:transparent}
input[type=checkbox]{accent-color:#72e0c1;vertical-align:middle;width:17px;height:17px}input[type=text],select{flex:1;min-width:130px}
.tags{margin-top:18px}.chip{padding:3px 9px;border-radius:6px;font-size:13px;background:#24324a;color:#c5d5f2}
.tags .chip,.core{color:#81e6c9;background:#12362f}.support{color:#ffd993;background:#403323}
nav{margin:24px 0;border-bottom:1px solid #29364c;gap:20px}nav button{background:none;border:0;border-radius:0;padding:12px 0;color:#a2b1c6}
nav .active{color:#81e6c9;border-bottom:3px solid}section,.card{border-radius:14px;border:1px solid #29364c;background:#151e2d;padding:18px;margin:16px 0}
.card{background:#101722}.grow{flex:1}.grid{display:grid;grid-template-columns:1fr 1fr;gap:18px;margin-top:14px}
.grid>*{min-width:0}.stack{display:flex;flex-direction:column;gap:12px}
.drop{border:1px dashed #516682;border-radius:9px;text-align:center;padding:12px;display:block;color:#a9c3e3;background:#162234}
.drop.over{border-color:#81e6c9}.drop img{display:block;width:100%;max-height:300px;object-fit:contain;margin-bottom:8px}
.line{padding:12px 0;border-bottom:1px solid #2a374c}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:14px}
#toast{position:fixed;bottom:22px;left:50%;transform:translateX(-50%);padding:12px 20px;border-radius:9px;background:#d7fff4;color:#103630;box-shadow:0 8px 30px #0008}
#toast:empty{display:none}#toast.bad{background:#ffd5d5;color:#68191c}
@media(max-width:760px){.grid{grid-template-columns:1fr}nav{gap:10px}nav button{font-size:13px}section,.card{padding:12px}main{margin-top:18px}}
</style></head><body><main>
<header><div><h1><b>FGO</b> Guardian <small>v2 / 讨伐准备</small></h1><small id="path">正在读取本地配置…</small></div>
<div class="row"><small id="dirty"></small><button disabled class="primary" id="save">保存配置</button></div></header>
<div class="tags"><span class="chip">锁定 · 禁止圣晶石回体及续关</span><span class="chip">禁止喂种火</span>
<span class="chip">满仓仅变还全部未锁定 1★–5★ 种火</span><span class="chip">锁屏安全 · 仅本机配置</span></div>
<nav></nav><div id="view"></div><div role="status" id="toast"></div></main>
<script>
'use strict';
const $=s=>document.querySelector(s);
function el(tag,cls='',...children){
 const n=document.createElement(tag); n.className=cls;n.append(...children);return n;
}
const row=(...a)=>el('div','row',...a), small=t=>el('small','',t);
function btn(text,fn,cls=''){const b=el('button',cls,text);b.onclick=fn;return b}
let state,cfg,tab=0,timer,revision=0,uploads=0;
function toast(msg,bad=false){
 clearTimeout(timer);$('#toast').textContent=msg;$('#toast').className=bad?'bad':'';
 timer=setTimeout(()=>$('#toast').textContent='',4500)
}
async function api(route,body){
 const res=await fetch('/api/'+route,body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
 const data=await res.json();if(!res.ok)throw Error(data.error||res.status);return data
}
function changed(){revision++;$('#dirty').textContent='有未保存的修改'}
function edit(fn){fn();changed();render()}
function field(obj,key,hint){
 const n=el('input');n.type='text';n.placeholder=hint;n.title=hint;n.value=obj[key]||'';
 n.oninput=()=>{obj[key]=n.value;changed()};return n
}
function check(obj,key,text){
 const n=el('input');n.type='checkbox';n.checked=!!obj[key];n.onchange=()=>{obj[key]=n.checked;changed()};
 return el('label','',n,' '+text)
}
function select(values,placeholder,value,fn){
 const n=el('select');n.title=placeholder;n.add(new Option(placeholder,''));
 for(const v of values)n.add(new Option(v.split('/').pop(),v));
 n.value=value||'';n.onchange=()=>fn(n.value);return n
}
function drop(r,key){
 const image=key==='image',input=el('input'),box=el('label','drop');
 input.type='file';input.hidden=true;input.accept=image?'.png,.jpg,.jpeg,.webp':'.json';
 if(image&&r.image){
   const img=el('img');img.src='/assets/'+r.image.split('/').map(encodeURIComponent).join('/');img.alt='队伍截图';box.append(img)
 }
 box.append(input,image?'拖入或选择队伍截图 · PNG / JPG / WebP':'拖入或选择 BBC 脚本 · JSON');
 async function upload(file){
  if(!file)return;
  if(file.size>15*1024*1024)return toast('文件超过 15 MB',true);
  uploads++;
  try{
   const content=await new Promise((resolve,reject)=>{
    const reader=new FileReader();reader.onload=()=>resolve(reader.result.split(',')[1]);reader.onerror=()=>reject(Error('读取失败'));reader.readAsDataURL(file)
   });
   const data=await api('upload',{kind:image?'image':'script',filename:file.name,content_b64:content});
   if(image)state.images.push(data.path);else{state.scripts.push(data.path);state.previews[data.path]=data}
   edit(()=>r[key]=data.path);toast('已上传，请保存配置')
  }catch(e){toast(e.message,true)}finally{uploads--;input.value=''}
 }
 input.onchange=()=>upload(input.files[0]);
 box.ondragover=e=>{e.preventDefault();box.classList.add('over')};box.ondragleave=()=>box.classList.remove('over');
 box.ondrop=e=>{e.preventDefault();box.classList.remove('over');upload(e.dataTransfer.files[0])};return box
}
function blueprint(p,r,i){
 const info=state.previews[r.script],badges=row();
 if(info){
  const names={core:'核心',support:'助战',backline:'后排'};
  Object.entries(info.slots).forEach(([k,v])=>badges.append(el('span','chip '+v,(+k+1)+' · '+names[v])));
  badges.append(small('御主礼装 #'+(info.master_equip??'未知')))
 }else badges.append(small('选择脚本后显示六个槽位和御主礼装'));
 return el('article','card',
  row(el('b','',String(i+1).padStart(2,'0')),field(r,'name','预设名称'),check(r,'enabled','启用预设'),
      btn('移除',()=>edit(()=>p.presets.splice(i,1)),'danger')),
  el('div','grid',
   el('div','stack',drop(r,'image'),select(state.images,'选择已有截图',r.image,v=>edit(()=>r.image=v))),
   el('div','stack',drop(r,'script'),select(state.scripts,'选择本地 BBC 脚本',r.script,v=>edit(()=>r.script=v)),
    badges,field(r,'notes','备注，例如换人顺序或礼装要求'))))
}
function pillars(view){
 const a=cfg.pillars;
 view.append(row(el('h2','grow','讨伐顺序 · '+a.length+' 柱'),btn('＋ 添加柱子',()=>edit(()=>a.push({name:'新柱子 '+(a.length+1),enabled_for_raid:false,presets:[]})))));
 a.forEach((p,i)=>{
  const move=d=>btn(d<0?'↑':'↓',()=>{if(a[i+d])edit(()=>[a[i],a[i+d]]=[a[i+d],a[i]])});
  const card=el('section','',row(el('b','',String(i+1).padStart(2,'0')),field(p,'name','柱子名称'),check(p,'enabled_for_raid','参与讨伐'),move(-1),move(1),
   btn('删除柱子',()=>{if(confirm('删除「'+p.name+'」及其预设？'))edit(()=>a.splice(i,1))},'danger')));
  p.presets.forEach((r,j)=>card.append(blueprint(p,r,j)));
  card.append(btn('＋ 添加预设',()=>edit(()=>p.presets.push({name:'阵容 '+(p.presets.length+1),image:'',script:'',enabled:true,notes:''}))));
  view.append(card)
 })
}
function policies(view){
 const b=cfg.bond_policy,list=el('datalist');list.id='servants';
 const lookup=new Map();
 for(const s of state.servants){
  const label=s.name+' · '+s.alias+' · '+s.star+'★ '+s.class+' #'+s.svt_id;
  lookup.set(label,s);list.append(new Option(label,label))
 }
 view.append(list);const grid=el('div','grid');view.append(grid);
 for(const [key,title] of [['dreamfire_whitelist','梦火白名单'],['backline_exclude','禁用后排']]){
  const dream=key==='dreamfire_whitelist',a=b[key],input=el('input');input.type='text';input.placeholder='搜索姓名、别名或编号';input.setAttribute('list','servants');
  const add=()=>{
   const s=lookup.get(input.value)||state.servants.find(x=>String(x.svt_id)===input.value||x.name===input.value);
   if(!s)return toast('请从候选列表中选择从者',true);
   if([...b.dreamfire_whitelist,...b.backline_exclude].some(x=>x.svt_id===s.svt_id))return toast('从者已在策略中',true);
   const {svt_id,name,alias}=s;edit(()=>a.push({svt_id,name,alias,...(dream?{allow_backline_bond:false}:{})}))
  };
  const card=el('section','stack',el('h2','',title+' · '+a.length),row(input,btn('添加',add)));
  a.forEach((s,i)=>{
   const line=row(el('div','grow',s.name,el('br'),small(s.alias+' #'+s.svt_id)));
   if(dream)line.append(check(s,'allow_backline_bond','允许后排羁绊'));
   line.classList.add('line');line.append(btn('移除',()=>edit(()=>a.splice(i,1)),'danger'));card.append(line)
  });grid.append(card)
 }
}
function tools(view){
 const output=el('section'),pillar=select(cfg.pillars.map(x=>x.name),'全部柱子','',()=>{}),source=select(state.scripts,'全部本地作业','',()=>{});
 function show(data){
  output.replaceChildren();
  if(data.feasible){
   for(const [key,label] of [['feasible','可行'],['infeasible','不可行']]){
    output.append(el('h2','',label+' · '+data[key].length));
    for(const m of data[key])output.append(el('div','line',m.title||m.id,el('br'),small(m.reasons?m.reasons.join(' / '):'评分 '+m.score+' · 剩余 COST '+m.remaining_cost+' · 后排 '+Object.values(m.backline).join('、'))))
   }
  }else if(data.box){
   output.append(el('h2','','预检结果'),small('从者 '+data.box.servants+' · 礼装 '+data.box.craft_essences+' · COST '+data.box.cost_max+' · 已启用 '+(data.raid_enabled.join('、')||'无')),el('pre','',JSON.stringify(data,null,2)))
  }else{
   output.append(el('h2','','Codex 多空间'),small(data.error||(data.workspaces.length?'本次仅查询，不切换空间':'当前登录未返回工作区，请检查默认 Codex 登录状态')));
   for(const w of data.workspaces)output.append(el('div','line',w.label||w.name||w.shortId,w.isSelected?' · 当前空间':w.eligibleForAutoSwitch?' · 可自动切换':' · 不参与切换'))
  }
 }
 const run=(text,route)=>btn(text,async e=>{
  const b=e.currentTarget;b.disabled=true;
  output.textContent='正在读取…';
  try{show(await api(route,{pillar:pillar.value,source:source.value}))}catch(err){output.textContent=err.message;toast(err.message,true)}finally{b.disabled=false}
 });
 view.append(el('section','stack',small('使用已保存的配置。预检中的槽位来自测试1样例。'),row(pillar,source),
 row(run('运行 Preflight 预检','preflight'),run('扫描可行作业 (Match Comps)','match-comps'),run('刷新 Codex 多空间状态','workspaces'))),output);
 show(state.preflight)
}
function render(){
 const view=$('#view');view.replaceChildren();
 $('nav').replaceChildren(...['柱子与预备阵容','梦火与后排策略','预检与作业匹配'].map((t,i)=>btn(t,()=>{tab=i;render()},i===tab?'active':'')));
 [pillars,policies,tools][tab](view)
}
$('#save').onclick=async()=>{
 if(uploads)return toast('请等待上传完成',true);
 const current=revision;$('#save').disabled=true;
 try{await api('config',cfg);if(revision===current)$('#dirty').textContent='已保存';toast('配置已保存')}
 catch(e){toast('保存失败 · '+e.message,true)}finally{$('#save').disabled=false}
};
window.onbeforeunload=e=>{if($('#dirty').textContent==='有未保存的修改'){e.preventDefault();e.returnValue=''}};
api('state').then(s=>{
 state=s;cfg=s.config;$('#path').textContent=s.config_path;
 for(const p of cfg.pillars){
  const rows=p.presets??p.blueprints??(p.script?[{name:p.name,image:p.image,script:p.script}]:[]);
  p.presets=rows.map(r=>({enabled:true,notes:'',image:p.image||'',...(typeof r==='string'?{script:r}:r)}));
  delete p.blueprints;delete p.script;delete p.image
 }
 render();$('#save').disabled=false
}).catch(e=>{$('#path').textContent='加载失败 · '+e.message;toast(e.message,true)});
</script></body></html>"""
