import { $, esc, options, t } from "./fields.js";

const presets = [
  [t("节省资源", "Economy"), t("低频使用，减少后台占用", "Occasional chats, lower memory use"), 2, 900, false, 3],
  [t("均衡模式", "Balanced"), t("常聊几个群，兼顾新会话", "Regular groups and new chats"), 6, 7200, true, 3],
  [t("性能优先", "Performance"), t("多群常驻，减少重复启动", "Keep frequent chats ready"), 6, 0, true, 6]
];
const number = (id, label, value, min=0) =>
  `<label>${label}<input id="${id}" type="number" required min="${min}" max="2147483647" value="${value}"></label>`;
const scope = [["group", t("群聊","Group")], ["private", t("私聊","Private")]];
const fallback = t("兜底策略", "Fallback");
const time = n => !n ? t("常驻","No timeout") : n < 3600 ? n/60 + t(" 分钟"," min") : n/3600 + t(" 小时"," h");

export function processForm({settings:s, counts:c}, catalog) {
  const excluded = new Set(s.prewarm_excluded);
  const models = [...new Set([...catalog.models, ...excluded])];
  const configs = [["", fallback], ...catalog.configs.map(x=>[x.id,x.name])];
  return `<div class="process-body">
    <div class="process-counts">${t("打开页面时", "At opening")} · ${t("暖会话","Warm")} <b>${c.warm}</b> · ${t("预备就绪","Ready")} <b>${c.ready}</b> · ${t("预热中","Starting")} <b>${c.starting}</b></div>
    <h3>${t("快速预设", "Presets")}</h3>
    <div class="presets">${presets.map(([title,hint,w,ttl,on,cap],i)=>
      `<button type="button" data-preset="${i}"><b>${title}</b><span>${hint}</span><small>${w} ${t("个暖会话","warm")} · ${time(ttl)} · ${on?cap:0} ${t("个预备","spare")}</small></button>`).join("")}</div>
    <small>${t("选择后可微调，保留启动清单和排除名单。保存时才生效，权限草稿单独保存。", "Adjust before saving. Lists are preserved. Permission drafts are saved separately.")}</small>
    <h3>${t("暖会话", "Warm sessions")}</h3>
    <div class="process-grid">
      ${number("warmLimit", t("每个 Provider 的上限","Limit per provider"), s.max_warm_processes,1)}
      ${number("warmTTL", t("空闲回收（秒）","Idle timeout (s)"), s.idle_ttl_seconds)}
    </div>
    <small>${t("续聊优先复用。两种空闲时间填 0 都表示不因空闲回收，仍受容量限制。", "Follow-ups reuse the session first. Set either timeout to 0 to disable idle expiry. Capacity limits still apply.")}</small>
    <h3><label class="process-check"><input id="standbyOn" type="checkbox" ${s.prewarm_enabled?"checked":""}>${t("启用预备进程","Enable standby processes")}</label></h3>
    <small>${t("未排除的组合在首次成功调用后按需预热。领走后立即安排补位，空闲超时回收不触发补位。", "Eligible combinations prewarm after first success. Claiming one schedules a refill immediately. Idle expiry alone never triggers a refill.")}</small>
    <fieldset id="standbyFields">
      <div class="process-grid">
        ${number("spareLimit", t("全局预备上限","Global standby limit"), s.prewarm_capacity,1)}
        ${number("spareTTL", t("预备空闲回收（秒）","Standby idle timeout (s)"), s.prewarm_idle_ttl_seconds)}
      </div>
      <h3>${t("启动时预热","Prewarm at startup")}</h3>
      <small>${t("按已保存的权限启动。优先保留这些组合，剩余名额按需分配。留空即可全部按需预热。", "Prioritize these combinations using saved permissions. Leave empty for on-demand only.")}</small>
      <div id="startupRows"></div>
      <div class="startup-add">
        <label>Provider<select id="startupModel">${options(catalog.models.map(x=>[x,x]))}</select></label>
        <label>${t("配置文件","Configuration")}<select id="startupConfig">${options(configs)}</select></label>
        <label>${t("会话","Chat")}<select id="startupScope">${options(scope)}</select></label>
        <button type="button" id="startupAdd" ${catalog.models.length?"":"disabled"}>${t("添加","Add")}</button>
      </div>
      ${models.length?`<details><summary>${t("排除预热的 Provider","Exclude providers")}</summary>
        ${models.map(m=>`<label class="process-check"><input type="checkbox" name="exclude" value="${esc(m)}" ${excluded.has(m)?"checked":""}>${esc(m)}</label>`).join("")}</details>`:""}
    </fieldset>
    <div class="process-sample"><b>${t("短文字会话实测 · 单个 agy.exe 私有内存", "Text sample · private memory per agy.exe")}</b>
      <div>155.4 MiB ${t("就绪","ready")} → 171.4 MiB ${t("第 1 轮","turn 1")} → 172.1 MiB ${t("第 2 轮","turn 2")}</div>
      <small>Windows · agy 1.5.31 · gemini-4-hydrogen-low<br>${t("一次实测，不含 AstrBot、MCP 子进程和媒体。长会话可能更高。", "One observation without media. Excludes AstrBot and MCP children. Longer chats may use more.")}</small>
    </div>
  </div>`;
}

export function setupProcesses({settings:s}, catalog) {
  const body = document.querySelector(".process-body");
  const rows = [...s.prewarm_startup];
  const excluded = () => [...body.querySelectorAll("[name=exclude]:checked")].map(el=>el.value);
  const invalid = row => !/^(group|private)\|[^|]*\|.+$/.test(row);
  function update() {
    const enabled = $("standbyOn").checked;
    // Keep removal available for legacy entries even when standby is off.
    for (const field of body.querySelectorAll("#standbyFields input[type=number],#standbyFields select"))
      field.disabled = !enabled;
    $("startupAdd").disabled = !enabled || !catalog.models.length;
    for (const field of body.querySelectorAll("[name=exclude]"))
      field.disabled = !enabled && !field.checked;
    for (const button of body.querySelectorAll("[data-preset]")) {
      const [, , w, ttl, on, cap] = presets[button.dataset.preset];
      const matches = +$("warmLimit").value===w && +$("warmTTL").value===ttl &&
        $("standbyOn").checked===on && (!on || (+$("spareLimit").value===cap && +$("spareTTL").value===0));
      button.setAttribute("aria-pressed", String(matches));
    }
    const bad = rows.some(invalid);
    const conflict = rows.some(row=>excluded().includes(row.split("|").slice(2).join("|")));
    const full = $("standbyOn").checked && rows.length > Number($("spareLimit").value);
    $("processes-error").textContent = bad ? t("启用前请移除格式错误的启动项。","Remove malformed entries before enabling standby.") :
      conflict ? t("请从启动清单或排除名单中移除重复的 Provider。", "Remove providers that are both excluded and selected for startup.") :
      full ? t("启动组合超过全局预备上限，请提高上限或移除组合。", "Increase the global limit or remove startup entries.") : "";
    body.closest("form").querySelector(".primary").disabled = enabled && (bad || conflict || full);
  }
  function renderRows() {
    $("startupRows").innerHTML = rows.map((row,i)=>{
      const [kind,cid,...rest] = row.split("|");
      const config = cid ? catalog.configs.find(x=>x.id===cid)?.name ?? cid : fallback;
      const display = invalid(row)
        ? `<span class="warn">${t("格式错误","Invalid entry")} · ${esc(row)}</span>`
        : `<span>${esc(rest.join("|"))} · ${esc(config)} · ${scope[kind==="group"?0:1][1]}</span>`;
      return `<div class="row">${display}
        <button type="button" class="link" data-remove="${i}">${t("移除","Remove")}</button></div>`;
    }).join("");
    update();
  }
  body.oninput = update;
  body.onclick = e => {
    const button = e.target.closest("button");
    if (!button) return;
    if (button.hasAttribute("data-preset")) {
      const [, , w, ttl, on, cap] = presets[button.dataset.preset];
      $("warmLimit").value=w;
      $("warmTTL").value=ttl;
      $("standbyOn").checked=on;
      if (on) {
        $("spareLimit").value=cap;
        $("spareTTL").value=0;
      }
      update();
    } else if (button.id==="startupAdd") {
      const row = [$("startupScope").value,$("startupConfig").value,$("startupModel").value].join("|");
      if (!rows.includes(row)) rows.push(row);
      renderRows();
    } else if (button.hasAttribute("data-remove")) {
      rows.splice(Number(button.dataset.remove),1);
      renderRows();
    }
  };
  renderRows();
  return () => ({
    max_warm_processes: +$("warmLimit").value,
    idle_ttl_seconds: +$("warmTTL").value,
    prewarm_enabled: $("standbyOn").checked,
    prewarm_capacity: +$("spareLimit").value,
    prewarm_idle_ttl_seconds: +$("spareTTL").value,
    prewarm_startup: rows,
    prewarm_excluded: excluded()
  });
}
