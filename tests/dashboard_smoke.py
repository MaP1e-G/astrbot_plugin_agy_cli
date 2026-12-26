"""Run with python tests/dashboard_smoke.py <chrome executable> <plugin_page_bridge.js>."""

import json
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "views" / "dashboard"
PARENT = """
<script>
const empty = {
  health:'new',
  search_support:{tested_version:'1.5.30',windows:true},
  document:{schema_version:1, profiles:[], bindings:{}, fallback_id:null, revision:0},
  templates:{blank:{},text:{search_web:false},image:{search_web:false},web:{read_url:false}}
};
const catalog = {
  configs:[{id:'club',name:'<Club>'},{id:'copy',name:'Copy'}], models:['model'],
  mcp_servers:[], bridge_tools:Array.from({length:100},(_,i)=>({
    name:'tool_'+i, source:'plugin', available:true
  }))
};
const states = new Map(), results = new Map();
const waiting=new Image();
waiting.src="/wait";
window.addEventListener("message", ({data:m, source})=>{
  const frame = [...document.querySelectorAll("iframe")].find(f=>f.contentWindow===source);
  if (!frame) return;
  const width=Number(frame.width);
  frame.getBoundingClientRect();
  if(m.test){
    results.set(width,m.test);
    if(results.size===4){
      document.body.textContent=JSON.stringify([...results.values()]);
      fetch("/done");
    }
    return;
  }
  if(m.channel!=='astrbot-plugin-page') return;
  const send = payload => source.postMessage({channel:m.channel,session:"test",...payload},'*');
  if(m.kind==='ready'){
    states.set(width,structuredClone(empty));
    if(width===1024||width===768)
      states.get(width).search_support={tested_version:'1.6.4',windows:false};
    if(width===1440)
      states.get(width).search_support={tested_version:'',windows:false};
    if(width===768) Object.assign(states.get(width),{health:'blocked',repair_token:'test-repair'});
    send({kind:'context',context:{target:'plugin_page',isDark:width===320||width===1024,
        locale:width===768?'en':'zh-CN'}});
    return;
  }
  if(m.kind!=='request') return;
  const state=states.get(width);
  let data, error;
  if(m.endpoint==='permissions/catalog') data=catalog;
  else if(m.endpoint==='permissions/schedule') data=state.schedule??{
    revision:0,generation:"v0",damaged:width===768,
    default:{enabled:false,wait_ms:3000,max_wait_ms:10000},overrides:{}
  };
  else if(m.endpoint==='permissions/schedule-save'){
    if(!m.body.default.enabled||m.body.overrides.club.wait_ms!==1500||
      m.body.overrides.copy.enabled) error='bad schedule';
    if(m.body.generation!=="v0"||m.body.confirm_repair!==(width===768)) error="bad repair";
    data=state.schedule={...m.body,revision:1,generation:"v1",damaged:false};
  }
  else if(m.endpoint==='permissions/processes') data={
    settings:{max_warm_processes:6,idle_ttl_seconds:7200,prewarm_capacity:6,
      prewarm_idle_ttl_seconds:0,prewarm_enabled:false,
      prewarm_startup:width===320?["<broken>","group||model"]:[],
      prewarm_excluded:width===320?["model"]:[]},
    counts:{warm:1,ready:0,starting:0},revision:'sample'
  };
  else if(m.endpoint==='permissions/process-save'){
    if(m.body.revision!=='sample'||m.body.settings.prewarm_capacity!==3||
        m.body.settings.prewarm_startup.join()!=='group|club|model') error='bad preset';
    data={...m.body,counts:{warm:1,ready:0,starting:0}};
  }
  else if(m.endpoint==='permissions/state') data=state;
  else if(m.endpoint==='permissions/preview') data={
    effective:{read_url:false,search_web:false,mcp_servers:[],bridge_tools:['tool_12'],
      enable_image_read:true,max_images_per_turn:3,enable_video_read:true,max_video_mb:100,
      max_video_seconds:120,enable_audio_read:true,max_audio_mb:10,max_audio_seconds:90,
      enable_file_read:true,max_file_mb:25,allowed_file_extensions:['pdf'],max_attachments_per_turn:5},
    profile:m.body.draft.fallback_id,restricted:['read_url'],
    model:{read_url:true},blocked:width===1440,search_status:width===1440?'platform':'check_on_start'
  };
  else if(m.endpoint==='permissions/save' && !state.document.revision){
    if (state.health==='blocked' && m.body.repair_token!=='test-repair') error="unconfirmed";
    state.document=m.body.draft??m.body;
    const original=state.document.profiles[0];
    original.rules.mcp_servers=['offline'];
    original.sources['mcp_servers:offline']='workspace';
    original.rules.bridge_tools.push('tool_13');
    original.sources['bridge_tools:tool_13']='former';
    state.document.bindings.retired=original.id;
    state.document.revision++;
    state.health='ok';
    data=state;
  }else error="conflict";
  send({kind:"response",requestId:m.requestId,ok:!error,data,error});
});
</script>
"""

CHECK = """
<script type="module">
function assert(value, msg){if (!value) throw Error(msg)}
const find = s=>document.querySelector(s);
const click = key=>find('[data-action="'+key+'"]').click();
const submit = ()=>find('dialog form').requestSubmit();
function set(el, v){el.value=v;el.dispatchEvent(new Event('change',{bubbles:true}))}
async function until(fn){
  for(let i=0;i<100;i++){
    if(fn())return;
    await new Promise(r=>setTimeout(r,5));
  }
  throw Error("Timed out: "+fn+" status="+find('#status')?.textContent);
}
function fits(){
  assert(document.documentElement.scrollWidth<=innerWidth,'overflow');
  const dialog=find('dialog');
  if(dialog.open) assert(dialog.scrollWidth<=dialog.clientWidth,'modal overflow');
}
function backdropClick(startInside=false){
  const dialog=find('dialog'), bounds=dialog.getBoundingClientRect();
  const outside={bubbles:true, clientX:1, clientY:1};
  const inside={bubbles:true, clientX:bounds.left+10, clientY:bounds.top+10};
  dialog.dispatchEvent(new PointerEvent('pointerdown',startInside?inside:outside));
  dialog.dispatchEvent(new PointerEvent('pointerup',outside));
  dialog.dispatchEvent(new PointerEvent('click',outside));
}
try {
  assert(window.AstrBotPluginView || window.AstrBotPluginPage, "Bridge SDK failed to load");
  if (!window.AstrBotPluginView && window.AstrBotPluginPage) {
    await until(()=>innerWidth && find('#app').getAttribute('aria-busy')==='false');
    assert(/升级|Upgrade/.test(find('#app').textContent),'missing compatibility notice');
    assert(!find('button'),'legacy controls enabled');
    fits();
    window.parent.postMessage({test:'legacy'},'*');
  } else {
  await until(()=>innerWidth && find('[data-action=new]'));
  const dark = [320,1024].includes(innerWidth);
  assert(document.documentElement.dataset.theme===(dark?'dark':'light'),'theme');
  assert(document.documentElement.lang===(innerWidth===768?'en':'zh-CN'),'locale');
  click('new');
  assert(find('#name').autofocus,'name focus target');
  find('[value="image"]').click();
  const notice=innerWidth===1440?/当前平台尚未通过禁搜验证/:/仅告警|only trigger a warning/;
  assert(notice.test(find('#notice').textContent),'version warning');
  find('#name').value='<Test>';
  fits(); submit(); fits();
  assert(!find('main test'),'unescaped name');
  click('processes');
  await until(()=>find('#standbyOn'));
  if(innerWidth===320){
    assert(find('#startupRows .warn').textContent.includes('<broken>'),'missing invalid row');
    assert(!find('broken')&&!find('[data-remove]').disabled,'legacy repair disabled');
    find('[data-remove]').click();
    find('[data-remove]').click();
    find('[name=exclude]').click();
  }
  find('[data-preset="1"]').click();
  assert(find('#standbyOn').checked,'preset');
  set(find('#startupConfig'),'club');
  find('#startupAdd').click();
  find('[name=exclude]').click();
  assert(find('#processes .primary').disabled,'conflicting exclusion');
  find('[name=exclude]').click();
  fits();find('#processes form').requestSubmit();
  await until(()=>!find('#processes').inert && !find('#processes').dataset.edited);
  click('schedule');
  await until(()=>find('[data-global]'));
  assert(!find('[data-global] input').checked,'delay default');
  if(innerWidth===768){
    assert(!find('#schedule form').checkValidity(),'repair must be confirmed');
    find('[name=repair]').click();
  }
  find('[data-global] input').click();
  set(find('[data-config=club] select'),'custom');
  set(find('[data-config=copy] select'),'off');
  const delay = find('[data-config=club] [name=wait_ms]');
  set(delay,'11');
  assert(!find('#schedule form').checkValidity(),'missing upper bound');
  set(delay,'1.5');
  fits();
  click('app');click('schedule');
  assert(find('[data-config=club] [name=wait_ms]').value==='1.5','lost draft');
  find('#schedule form').requestSubmit();
  await until(()=>!find('#schedule').inert && !find('#schedule').dataset.edited);
  assert(find('[data-config=club] [name=wait_ms]').value==='1.5','schedule save');
  click('app');
  assert(find('#app main').textContent.includes('<Test>'),'lost draft');
  set(find('[data-rule=bridge_tools]'),'list');
  const search=find('[type=search]');
  search.value='tool_12';search.dispatchEvent(new Event('input',{bubbles:true}));
  click('all');fits();
  click('bind');
  backdropClick();
  assert(find('dialog').open,'binding dismissed');
  const id=find('[name=b0]').options[1].value;
  for (const s of document.querySelectorAll('dialog select')) s.value=id;
  fits();submit();
  click('preview');
  await until(()=>find('#result .warn'));
  const warning=find('#result .warn').textContent;
  if(innerWidth===1440){
    assert(notice.test(warning)&&warning.includes('暂停聊天'),'unsupported platform');
  }else{
    const tested=innerWidth===1024||innerWidth===768?'1.6.4':'1.5.30';
    assert(warning.includes(tested),'missing tested version');
    assert(/静态检查通过|Static checks passed/.test(warning),'preview');
  }
  fits();
  const popup=find('dialog'), header=find('dialog header');
  const close=find('dialog [data-action=close]');
  const initialTop=close.getBoundingClientRect().top;
  const body=find('.preview-body');
  body.scrollTop=body.scrollHeight;
  assert(body.scrollTop>0,'preview not scrollable');
  assert(close.getBoundingClientRect().top===initialTop,'close button scrolled away');
  assert(header.getBoundingClientRect().top>=popup.getBoundingClientRect().top,'header clipped');
  assert(body.getBoundingClientRect().top>=header.getBoundingClientRect().bottom,'header overlap');
  const last=find('#result').lastElementChild.getBoundingClientRect();
  assert(last.bottom<=popup.getBoundingClientRect().bottom,'last row clipped');
  find('#result').click();
  assert(popup.open,'inside click dismissed preview');
  backdropClick(true);
  assert(popup.open,'drag out dismissed preview');
  backdropClick();
  assert(!popup.open,'backdrop did not close preview');
  click('preview');
  await until(()=>find('#result .warn'));
  assert(find('.preview-body').scrollTop===0,'reopened at old scroll position');
  click('close');
  assert(!popup.open,'close button failed');
  click('save');fits();
  if(innerWidth===768)
    assert(find('dialog').textContent.includes('damaged records'),'repair warning');
  submit();
  await until(()=>!find('dialog').open);
  const state=await window.AstrBotPluginView.apiGet("permissions/state");
  assert(state.document.profiles[0].rules.bridge_tools.join()==='tool_12,tool_13','filter');
  assert(state.document.fallback_id===id && state.document.bindings.club===id,'bindings');
  find('[data-action=forget][data-name="tool_13"]').click();
  find('input[value=tool_13]').click();
  click('copy');
  assert(/跳过 1|omit 1/.test(find('dialog').textContent),'missing copy warning');
  submit();
  assert(findAll('nav button')===2,'copy');
  assert(!find('[data-name="offline"]'),'copied unavailable tool');
  assert(find('[data-rule=mcp_servers]').value==='off','lost explicit deny');
  assert(find('input[value=tool_13]')?.checked,'reselection did not update the origin');
  assert(find('input[value=tool_12]')?.checked,'lost available tool');
  find('nav [data-i="0"]').click(); click('delete');submit();
  assert(find('dialog').open && find('#error').textContent,'must resolve references');
  assert(![...document.querySelectorAll('dialog option')].some(o=>o.value===id),
         'deleted policy still selectable');
  const labels = [...document.querySelectorAll('dialog label')];
  const retired = labels.find(el=>el.textContent.includes('retired'));
  assert(retired && retired.querySelectorAll('option').length===2,
         'cannot rebind a retired configuration');
  for (const s of document.querySelectorAll('dialog select')) s.value='';
  submit();fits();
  click('save');
  assert(find('dialog').textContent.includes('retired'),'missing removed binding');
  submit();
  await until(()=>find('#error')?.textContent);
  assert(find('#error').textContent && !find('#save').disabled,'conflict');
  click('close');click('reset');submit();
  assert(findAll('nav button')===1 && find('#save').disabled,'reset');
  find('[data-action=tab][data-i="1"]').click();fits();
  window.parent.postMessage({test:'pass'},'*');
  }
} catch(e) {window.parent.postMessage({test:innerWidth+' '+e+' '+e.stack},'*')}
function findAll(s){return document.querySelectorAll(s).length}
</script>
"""


class FixtureServer(ThreadingHTTPServer):
    # Four sandboxed frames fetch their SDK and ES modules concurrently.
    request_queue_size = 64


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path in {"/wait", "/done"}:
            if self.path == "/wait":
                self.server.done.wait(10)
            else:
                self.server.done.set()
            self.send_response(204)
            self.end_headers()
            return
        if self.path == "/":
            html = (
                "<!doctype html><body>"
                + PARENT
                + "".join(
                    f'<iframe width="{size}" height="{360 if size == 320 else 600}" '
                    'sandbox="allow-scripts allow-forms allow-downloads" '
                    'src="/demo"></iframe>'
                    for size in (320, 768, 1024, 1440)
                )
            )
            mime = "text/html"
        elif self.path == "/demo":
            html = (ROOT / "index.html").read_text(encoding="utf8")
            html = html.replace("</body>", '<script src="/sdk.js"></script>' + CHECK + "</body>")
            mime = "text/html"
        elif self.path == "/sdk.js":
            html = self.server.sdk
            mime = "text/javascript"
        elif self.path in {
            "/app.js",
            "/fields.js",
            "/processes.js",
            "/scheduling.js",
            "/style.css",
        }:
            html = (ROOT / self.path[1:]).read_text(encoding="utf8")
            mime = "text/css" if self.path.endswith(".css") else "text/javascript"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode())


def check(chrome, sdk, expected="pass"):
    with (
        FixtureServer(("127.0.0.1", 0), Fixture) as server,
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp,
    ):
        server.sdk = Path(sdk).read_text(encoding="utf8")
        server.done = threading.Event()
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            html = subprocess.check_output(
                [
                    chrome,
                    "--headless=new",
                    "--window-size=1600,1000",
                    "--no-first-run",
                    "--disable-background-networking",
                    f"--user-data-dir={tmp}",
                    "--dump-dom",
                    f"http://127.0.0.1:{server.server_port}/",
                ],
                timeout=35,
                encoding="utf8",
            )
        finally:
            server.shutdown()
        result = json.loads(html.split("<body>")[1].split("</body>")[0])
        print("expected", expected, "observed", result)
        assert expected in {"legacy", "pass"} and result == [expected] * 4


if __name__ == "__main__":
    check(*sys.argv[1:])
