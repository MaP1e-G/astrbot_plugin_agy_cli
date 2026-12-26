import { processForm, setupProcesses } from "./processes.js";
import { scheduleForm, setupSchedule } from "./scheduling.js";
import { $, btn, deny, esc, fields, icon, inherit, inventory, nameOf, options, row, t } from "./fields.js";

const sdk = window.AstrBotPluginView;
const app = $("app"), modal = $("modal");
const tools = ["mcp_servers", "bridge_tools"];
const expanded = new Set();
const current = () => draft.profiles.find(p => p.id === selected);
const dirty = () => JSON.stringify(saved) !== JSON.stringify(draft);
const fallback = () => t("兜底策略", "Fallback");
const unbound = () => t("未绑定，使用兜底", "Unbound · use fallback");
const choices = () => draft.profiles.map(p => [p.id, p.name]);
const profileName = id => draft.profiles.find(p => p.id === id)?.name ?? inherit();
let saved, draft, catalog, templates, health, selected, searchSupport, saving = false, tab = 0, requestId = 0;
let generation, repairToken;
let page = "app";

async function request(promise) {
  let timer;
  try {
    return await Promise.race([promise, new Promise((_, reject) => {
      timer = setTimeout(() => reject(Error("timeout")), 20000);
    })]);
  } finally {
    clearTimeout(timer);
  }
}

function errorText(e, key="app") {
  const msg = String(e.message);
  if (/404|not found/i.test(msg)) return t("未找到权限管理接口，请检查插件状态及 AstrBot 版本。", "Permission API unavailable. Check the plugin and AstrBot version.");
  if (/timeout/i.test(msg)) return t("控制台响应超时。若刚才尝试保存，请先核对修订号。", "Dashboard timeout. Check the revision before retrying a save.");
  if (/409|conflict/.test(msg)) return t("版本冲突。草稿已保留，请核对后重新载入。", "Version conflict. Review your draft before reloading.");
  if (/403|401|forbidden/.test(msg)) return t("请使用 Dashboard 管理员账号登录。", "Sign in as a Dashboard administrator.");
  if (/400|413|invalid_|too_large/.test(msg)) {
    if (key==="processes") return t("请检查进程上限、启动清单和排除名单。","Check process limits, startup entries and exclusions.");
    if (key==="schedule") return t("请检查防抖时间和配置文件覆盖设置。","Check delay limits and configuration overrides.");
    return t("请检查规则、配置绑定、名单来源和草稿大小。", "Check rules, bindings, tool origins and draft size.");
  }
  if (key==="schedule") return t("无法读写会话调度文件，请检查 scheduling.json 和插件数据目录权限。","Cannot access scheduling.json. Check the plugin data directory permissions.");
  return t("无法完成请求，请检查插件状态后重试。", "Request failed. Check the plugin and retry.");
}

function accept(state) {
  searchSupport = state.search_support;
  saved = state.document;
  templates = state.templates;
  health = state.health;
  generation = state.generation;
  repairToken = state.repair_token;
  reset();
}

function reset() {
  draft = structuredClone(saved);
  if (!current()) selected = draft.profiles[0]?.id;
  finish();
}

async function load() {
  if (!sdk) {
    app.setAttribute("aria-busy", "false");
    app.textContent = window.AstrBotPluginPage
      ? t("当前 AstrBot 缺少新版管理页接口。请升级后管理策略，已有策略仍由插件执行。", "This AstrBot version lacks the required dashboard API. Upgrade to manage policies. Saved policies remain active.")
      : t("请从 AstrBot 控制台打开 AGY CLI。", "Open AGY CLI from the AstrBot dashboard.");
    return;
  }
  app.inert = true;
  app.setAttribute("aria-busy", "true");
  try {
    await request(sdk.ready());
    const [state, data] = await request(Promise.all(["state", "catalog"].map(k => sdk.apiGet("permissions/" + k))));
    catalog = data;
    accept(state);
  } catch (e) {
    if (!saved) app.innerHTML = btn("reload", t("重试", "Retry"));
    $("status").textContent = errorText(e);
  } finally {
    app.inert = false;
    app.setAttribute("aria-busy", "false");
  }
}

function refresh() {
  const changed = dirty();
  $("save").disabled = !changed && ["new", "ok"].includes(health);
  $("reset").disabled = !changed;
  $("revision").textContent = (changed ? t("未保存 · ", "Unsaved · ") : "") +
    t("修订 ", "Revision ") + saved.revision;
  $("status").textContent = "";
}

function warning(reason) {
  const tested = esc(searchSupport.tested_version);
  if (!tested || reason === "platform") return t("当前平台尚未通过禁搜验证。禁止原生搜索的策略会暂停聊天。", "Search restrictions are unverified on this platform. Policies that deny native search will pause chat.");
  const reasons = {
    sandbox: t("尚未验证 CLI 沙箱模式。", "CLI sandbox mode is unverified."),
    missing_model: t("请指定模型，以便启动时核对。", "Select a model so it can be checked on startup."),
    page_access: t("请同时禁止网页读取。", "Deny page access as well."),
    local_hooks: t("工作区已有自定义 Hook，插件不会覆盖。", "Existing workspace hooks will be preserved."),
  };
  if (reason === "check_on_start") return t(
    `静态检查通过。发送前还会核对内部 Agent、模型、工作区和保护文件。已实测 agy ${tested}，版本差异仅记入日志。第三方工具仍可能联网。`,
    `Static checks passed. The agent, model, workspace and guard files are checked before sending. Tested with agy ${tested}. Other versions only trigger a log warning. Third-party tools may still access the network.`);
  const details = t(`禁搜须同时禁止网页读取。暂不支持 CLI 沙箱和已有工作区 Hook。已实测 agy ${tested}，版本差异仅告警。运行时校验失败会暂停该策略下的聊天。`,
    `Search denial requires page access to be disabled. CLI sandbox mode and existing workspace hooks are unsupported. Tested with agy ${tested}. Other versions only trigger a warning. Failed runtime checks pause chat under this policy.`);
  return reasons[reason] ? t("请求将暂停。", "Request blocked. ") + reasons[reason] + " " + details : details;
}
const note = text => text ? '<div class="note warn">' + text + '</div>' : "";
function render() {
  const p = current();
  const state = {
    backup: t("已从同一修订的副本恢复。保存可修复主文件。", "Recovered from a matching backup. Save to repair."),
    blocked: t("权限记录损坏。请求已暂停，请先核对备份。保存会用当前草稿重建策略。", "Damaged records. Requests are blocked. Check backups before replacing policies."),
    write_error: t("上次写入失败。仍使用上次提交的版本。", "Write failed. The last committed version remains active.")
  };
  const tabs = [t("联网与工具", "Web & tools"), t("图片与附件", "Media & files")];
  const keys = Object.keys(fields).slice(...(tab ? [4] : [0, 4]));
  const nav = draft.profiles.map((item, i) => {
    const n = Object.values(draft.bindings).filter(id => id === item.id).length;
    const summary = t(n + " 个直接绑定", n + " direct bindings") + (draft.fallback_id === item.id ? " · " + fallback() : "");
    return btn("choose", `<span>${esc(item.name)}<small>${summary}</small></span>`, "",
      `data-i="${i}" aria-pressed="${item === p}"`);
  }).join("");
  app.innerHTML = `
    ${note(state[health])}
    <div class="layout"><aside><div class="row">
      <h2>${t("策略", "Policies")} · ${draft.profiles.length}</h2>
      ${p ? `<select class="mobile" id="mobile" aria-label="${t("策略","Policy")}">${options(choices(), selected)}</select>` : ""}
      ${btn("new", icon("M12 5v14M5 12h14") + t("新建", "New"))}</div>
      <nav>${nav}</nav></aside>
    <main>${p ? `
      <div class="row"><h2>${esc(p.name)}</h2><div class="actions">
        ${btn("rename", t("重命名", "Rename"))}${btn("copy", t("复制", "Copy"))}
        ${btn("delete", t("删除", "Delete"), "link danger")}</div></div>
      <p>${t("继承模型与插件的设置。策略只能收紧权限，无法开启已关闭的能力。", "Policies can only restrict capabilities inherited from the model and plugin.")}</p>
      ${p.rules.search_web === false ? note(warning()) : ""}
      <div class="switch tabs">${tabs.map((name, i) => btn("tab", name, "", `data-i="${i}" aria-pressed="${i === tab}"`)).join("")}</div>
      <section class="box">${keys.map(k => row(k, {...p, expanded: [...expanded]})).join("")}</section>
    ` : `<section class="box empty"><h2>${t("尚未添加权限策略", "No policies yet")}</h2>
      <p>${t("默认沿用模型与插件设置。创建策略后即可绑定 AstrBot 配置文件，或设为未绑定会话的兜底。", "Model and plugin settings apply. Create a policy to bind to AstrBot configurations or set as the fallback.")}</p>
      ${btn("new", t("新建策略", "Create policy"), "primary")}</section>`}
      <footer><small id="revision"></small><div class="actions">
        ${btn("reset", t("撤销全部", "Discard all"), "", 'id="reset"')}
        ${btn("save", t("保存全部", "Save all"), "primary", 'id="save"')}</div></footer>
    </main></div>`;
  if (p) for (const k of tools) inventory(k, p, catalog[k]);
  header();
  refresh();
}

function header() {
  const pages = [["app",t("权限策略","Permissions")],["processes",t("进程管理","Processes")],["schedule",t("会话调度","Scheduling")]];
  const top = $("top");
  top.hidden = false;
  top.innerHTML = `<div class="flex"><h1>AGY CLI</h1>
    <div class="pages" role="group" aria-label="${t("管理页面","Dashboard pages")}">
      ${pages.map(([key,name])=>btn(key,name,"",`aria-pressed="${key===page}"`)).join("")}
    </div></div>
    <div class="actions">${btn("reload",t("重新载入","Reload"))}
      ${page === "app" ? btn("bind", t("配置绑定","Bindings"), "") + btn("preview", t("生效预览","Preview"), "") : ""}
    </div>`;
}

function changePage(next) {
  if (page === next) return;
  const keyboard = $("top").querySelector("button:focus-visible");
  $(page).hidden = true;
  page = next;
  $(page).hidden = false;
  $("status").textContent = "";
  header();
  if (keyboard) $("top").querySelector("[aria-pressed=true]").focus({preventScroll:true});
  window.scrollTo(0,0);
  if (page !== "app" && !$(page).dataset.edited) loadSettings(page);
}

async function loadSettings(key) {
  const panel = $(key);
  saving = true;
  panel.inert = true;
  panel.setAttribute("aria-busy","true");
  $("status").textContent = t("正在载入…","Loading…");
  try {
    const [state, data] = await request(Promise.all([
      sdk.apiGet("permissions/"+key),sdk.apiGet("permissions/catalog")
    ]));
    showSettings(key,state,data);
    $("status").textContent = "";
  } catch(e) {
    $("status").textContent = errorText(e, key);
  } finally {
    panel.inert = saving = false;
    panel.setAttribute("aria-busy","false");
  }
}

function showSettings(key, state, data) {
  const panel = $(key);
  const process = key === "processes";
  const label = process ? t("保存进程设置","Save process settings") : t("保存调度设置","Save schedule");
  delete panel.dataset.edited;
  panel.innerHTML = `<form>
    ${process ? processForm(state,data) : scheduleForm(state,data)}
    <footer><div><small>${t("仅保存本页设置","Saves this page only")}</small>
    <p id="${key}-error" class="warn" role="alert"></p></div>
    <div class="actions"><button type="button" class="undo" disabled>${t("撤销修改","Undo changes")}</button>
    <button class="primary">${label}</button></div></footer></form>`;
  const form = panel.querySelector("form");
  const undo = form.querySelector(".undo");
  const read = process ? setupProcesses(state, data) : setupSchedule(state);
  const mark = () => {
    panel.dataset.edited = "true";
    undo.disabled = false;
    form.querySelector("footer small").textContent = t("未保存 · 仅保存本页设置","Unsaved · This page only");
  };
  form.oninput = form.onchange = mark;
  form.onclick = e => {
    if (e.target.closest("[data-preset],#startupAdd,[data-remove]")) mark();
  };
  undo.onclick = () => showSettings(key,state,data);
  form.onsubmit = async e => {
    e.preventDefault();
    if (saving || form.querySelector(".primary").disabled) return;
    saving = panel.inert = true;
    try {
      const endpoint = process ? "process-save" : "schedule-save";
      const body = process ? {revision:state.revision,settings:read()} : read();
      const updated = await request(sdk.apiPost("permissions/"+endpoint,body));
      showSettings(key, updated, data);
      panel.querySelector("footer small").textContent = t("已保存","Saved");
    } catch(e) {
      $(key+"-error").textContent = errorText(e, key);
    } finally {
      saving = panel.inert = false;
    }
  };
}

function dialog(title, content, handler, label = t("确定", "Confirm")) {
  modal.dataset.trigger = document.activeElement?.dataset.action || "";
  modal.innerHTML = `<form><header><h2 id="modalTitle">${title}</h2>
    ${btn("close", t("关闭", "Close"))}</header>${content}
    <p class="warn" id="error" role="alert"></p>
    ${handler ? `<footer>${btn("close", t("取消", "Cancel"), "")}<button class="primary">${label}</button></footer>` : ""}
    </form>`;
  modal.querySelector("form").onsubmit = e => {
    e.preventDefault();
    if (!saving && handler) handler(new FormData(e.target));
  };
  modal.showModal();
  modal.querySelector("#name")?.focus();
}

function finish() {
  const trigger = document.activeElement;
  const action = modal.open ? modal.dataset.trigger : trigger?.dataset.action;
  modal.close();
  expanded.clear();
  render();
  if (!action) return;
  const focus = app.querySelector(`[data-action="${action}"]:not(:disabled)`) ??
    app.querySelector('nav [aria-pressed=true]') ?? app.querySelector('[data-action=new]');
  (focus?.offsetWidth ? focus : $("mobile"))?.focus({preventScroll:true});
}

function copyPolicy(original) {
  const copy = structuredClone(original);
  let skipped = 0;
  for (const field of tools) {
    if (!copy.rules[field]) continue;
    const entries = new Map(catalog[field].map(x => [x.name, x]));
    copy.rules[field] = copy.rules[field].filter(name => {
      const key = field + ":" + name;
      const entry = entries.get(name);
      if (entry?.available && entry.source && copy.sources?.[key] === entry.source) return true;
      delete copy.sources?.[key];
      skipped++;
      return false;
    });
  }
  return {copy, skipped};
}

function edit(action) {
  const {copy, skipped} = action === "copy" ? copyPolicy(current()) : {};
  const adding = action === "new";
  const rename = action === "rename";
  const value = adding ? "" : current().name + (rename ? "" : t(" 副本", " copy"));
  const titles = {new:t("新建策略","New policy"), rename:t("重命名策略","Rename policy"), copy:t("复制策略","Copy policy")};
  const presets = [
    ["blank", t("空白策略", "Blank"), t("全部继承", "Inherit everything")],
    ["text", t("纯文字聊天", "Text chat"), t("关闭工具、联网和所有媒体", "Disable tools, web and media")],
    ["image", t("图文聊天", "Image chat"), t("仅继承图片理解", "Inherit images only")],
    ["web", t("联网问答", "Web Q&A"), t("仅继承网页读取与搜索", "Inherit page access and search only")]
  ];
  dialog(titles[action], `
    ${skipped ? note(t(`副本将跳过 ${skipped} 个不可用或来源无法核验的工具，原策略不变。`,
      `The copy will omit ${skipped} unavailable or unverified tools. The original is unchanged.`)) : ""}
    ${adding ? `<fieldset class="templates"><legend>${t("从模板开始","Start from a template")}</legend>
      ${presets.map(([id,name,desc]) => `<label><input type="radio" name="preset" value="${id}" ${id==="blank"?"checked":""}>
      <span>${name}<small>${desc}</small></span></label>`).join("")}</fieldset>
      <div id="notice"></div>` : ""}
    <label>${t("策略名称","Policy name")}<input autofocus required id="name" value="${esc(value)}"></label>`, form => {
    const name = $("name").value.trim();
    if (!name || draft.profiles.some(p => p.name === name && !(rename && p === current()))) {
      $("error").textContent = t("请输入非空且不重复的名称。", "Enter a unique, non-empty name.");
      return;
    }
    if (rename) current().name = name;
    else {
      selected = Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2,"0")).join("");
      const data = adding ? {rules:structuredClone(templates[form.get("preset")])} : copy;
      draft.profiles.push({...data, id:selected, name});
      tab = 0;
    }
    finish();
  });
  if (adding) modal.querySelector("fieldset").onchange = e => {
    $("notice").innerHTML = templates[e.target.value].search_web === false ? note(warning()) : "";
  };
}

function configs(includeRemoved = false) {
  const all = new Map(catalog.configs.map(c => [c.id, c.name]));
  const bindings = includeRemoved ? {...saved.bindings, ...draft.bindings} : draft.bindings;
  for (const id of Object.keys(bindings)) {
    if (!all.has(id)) all.set(id, t("已失效", "Missing") + " · " + id);
  }
  return [...all];
}

function bindings(remove = false) {
  const remaining = choices().filter(([id]) => !remove || id !== selected);
  const known = new Set(catalog.configs.map(c => c.id));
  const targets = configs().filter(([id]) => !remove || draft.bindings[id] === selected);
  if (!remove || draft.fallback_id === selected) targets.unshift([null, fallback()]);
  const rows = targets.map(([id, name], i) => {
    const value = id === null ? draft.fallback_id : Object.hasOwn(draft.bindings, id) ? draft.bindings[id] : "";
    const available = id === null || known.has(id) ? remaining : remaining.filter(([key]) => key === value);
    const items = [["", id === null ? inherit() : unbound()], ...available];
    if (remove) items.unshift([" ", t("请选择处理方式", "Choose replacement")]);
    return `<label class="row item"><span>${esc(name)}</span>
      <select name="b${i}">${options(items, remove ? " " : value || "")}</select></label>`;
  }).join("");
  dialog(remove ? t("删除策略", "Delete policy") : t("配置绑定", "Bindings"), `
    ${remove ? `<b>${esc(current().name)}</b>` : ""}
    <p class="note">${remove ? t("删除会影响以下引用。请逐项选择替换策略或解除绑定。", "Replace or clear each reference before deletion.") :
      t("每份 AstrBot 配置只绑定一条策略。未绑定和无法识别来源的请求使用兜底。", "Bind one policy per AstrBot configuration. Unbound and unidentified requests use the fallback.")}</p>${rows}`, form => {
    const values = targets.map((_, i) => form.get("b"+i));
    if (values.includes(" ")) {
      $("error").textContent = t("请处理全部引用。", "Resolve every reference.");
      return;
    }
    const map = new Map(Object.entries(draft.bindings));
    targets.forEach(([id], i) => {
      if (id === null) draft.fallback_id = values[i] || null;
      else if (values[i]) map.set(id, values[i]);
      else map.delete(id);
    });
    draft.bindings = Object.fromEntries(map);
    if (remove) {
      draft.profiles = draft.profiles.filter(p => p.id !== selected);
      selected = draft.profiles[0]?.id;
    }
    finish();
  });
}

function preview() {
  const filter = (key, title, items) =>
    `<label>${title}<select id="${key}">${options(items)}</select></label>`;
  dialog(t("生效预览", "Effective permissions"), `
    <div class="preview-body">
    <p>${t("使用当前草稿模拟。Bridge 仅列出候选，实际调用还要核验发送人和宿主权限。", "Draft simulation. Bridge candidates still require sender and host authorization.")}</p>
    <div class="filters">
    ${filter("config", t("配置文件","Configuration"), [...catalog.configs.map(c => [c.id,c.name]), ["",t("未知来源","Unknown")]])}
    ${filter("model", t("模型","Model"), catalog.models.map(id => [id,id]))}
    ${filter("group", t("会话","Chat"), [["1",t("群聊","Group")],["0",t("私聊","Private")]])}
    ${filter("simulate", t("策略","Policy"), [["",t("按绑定","By binding")],...choices()])}</div>
    <div id="result" aria-live="polite"></div></div>`);
  modal.querySelector(".filters").onchange = compute;
  compute();
}

function describe(value) {
  if (Array.isArray(value)) return value.length ? value.join(", ") : deny();
  if (value === true) return t("允许", "Allowed");
  if (value === false) return deny();
  return value || t("不限", "Unlimited");
}

async function compute() {
  const id = ++requestId, result = $("result");
  if (!$("model").value) {
    result.textContent = t("未发现已加载的 AGY 模型。", "No AGY models loaded.");
    return;
  }
  result.textContent = "…";
  try {
    const data = await request(sdk.apiPost("permissions/preview", {
      draft, config:$("config").value || null, provider:$("model").value,
      group:$("group").value === "1", simulate:$("simulate").value || null
    }));
    if (id !== requestId) return;
    const rows = Object.entries(data.effective).map(([key, value]) => {
      const parent = fields[key][5];
      const inactive = parent && !data.effective[parent];
      const reason = inactive ? t("此类别已禁用", "Category disabled") :
        data.restricted.includes(key) ? t("策略限制","Policy limit") :
        tools.includes(key) && JSON.stringify(value) !== JSON.stringify(data.model[key]) ?
          t("目录或来源限制","Catalog or origin") : t("模型与插件", "Model & plugin");
      return `<div class="row item"><div>${nameOf(key)}<p>${reason} · ${t("上限","Base")} ${esc(describe(data.model[key]))}</p></div>
        <strong>${inactive ? "—" : esc(describe(value))}</strong></div>`;
    });
    const message = data.search_status === "check_on_start" || data.blocked ? note(warning(data.search_status)) : "";
    result.innerHTML = `<h3>${esc(profileName(data.profile))}</h3>${message}${rows.join("")}`;
  } catch (e) {
    if (id === requestId) result.textContent = errorText(e);
  }
}

function confirmSave() {
  const resolve = (doc, id) => {
    const key = id !== null && Object.hasOwn(doc.bindings, id) ? doc.bindings[id] : doc.fallback_id;
    return doc.profiles.find(p => p.id === key);
  };
  const rows = [[null, fallback()], ...configs(true)];
  let blocked = false;
  const changes = rows.flatMap(([id, name]) => {
    const before = resolve(saved, id), after = resolve(draft, id);
    if (after?.rules.search_web === false) blocked = true;
    const sameBinding = id === null || saved.bindings[id] === draft.bindings[id];
    if (sameBinding && JSON.stringify(before) === JSON.stringify(after)) return [];
    return [`<div class="row item"><b>${esc(name)}</b>
      <span>${esc(before?.name ?? inherit())} → ${esc(after?.name ?? inherit())}</span></div>`];
  });
  dialog(t("确认保存全部更改", "Save all changes"), `
    <p>${t("仅影响后续请求。兜底变更也影响来源未知的请求。", "Changes apply to future requests. Fallback changes also affect unidentified requests.")}</p>
    ${changes.join("") || t("已知配置的生效策略未变化。", "No effective policy changes for known configurations.")}
    ${blocked ? note(warning()) : ""}
    ${health === "blocked" ? note(t("这将替换损坏的权限记录，未配置的限制将丢失。", "This replaces damaged records. Unspecified restrictions will be lost.")) : ""}`,
    async () => {
      saving = true;
      modal.inert = true;
      try {
        const body = health === "blocked" ? {draft, repair_token: repairToken} : {draft, generation};
        accept(await request(sdk.apiPost("permissions/save", body)));
        $("status").textContent = t("已保存。", "Saved.");
      } catch (e) {
        $("error").textContent = errorText(e);
      } finally {
        saving = false;
        modal.inert = false;
      }
    }, health === "blocked" ? t("确认重建", "Rebuild records") : t("保存", "Save"));
}

function setList(key, list) {
  const p = current();
  if (list === undefined) delete p.rules[key];
  else p.rules[key] = list;
  for (const pin of Object.keys(p.sources ?? {})) {
    if (pin.startsWith(key + ":") && !list?.includes(pin.slice(key.length+1))) delete p.sources[pin];
  }
  if (list?.length && tools.includes(key)) {
    const origins = new Map(catalog[key].map(x => [x.name, x.source]));
    for (const name of list) {
      const origin = origins.get(name);
      if (origin) (p.sources ??= {})[key + ":" + name] ??= origin;
    }
  }
  if (p.sources && !Object.keys(p.sources).length) delete p.sources;
}

function selectItems(container, action, name) {
  const key = container.dataset.list;
  const chosen = new Set(current().rules[key]);
  if (action === "forget") chosen.delete(name);
  else for (const input of container.querySelectorAll("input[type=checkbox]")) {
    const checked = action === "all" || (action === "single" && input.checked);
    if (checked) chosen.add(input.value);
    else chosen.delete(input.value);
  }
  setList(key, [...chosen].sort());
  inventory(key, current(), catalog[key]);
  refresh();
}

function valid() {
  const bad = app.querySelector("input:invalid");
  if (bad) bad.reportValidity();
  return !bad;
}

app.addEventListener("input", ({target}) => {
  const key = target.dataset.rule;
  if (target.type === "number") {
    if (!target.validity.valid) return;
    if (target.value === "") delete current().rules[key];
    else current().rules[key] = target.valueAsNumber;
  } else if (target.hasAttribute("data-ext")) {
    const items = target.value.split(/[,，\s]+/).filter(Boolean).map(x => x.toLowerCase().replace(/^\.+/, ""));
    const ok = items.every(x => /^[a-z0-9]+$/.test(x));
    target.setCustomValidity(ok ? "" : t("格式只允许英文字母和数字。","Use letters and digits only."));
    if (!ok) return;
    setList("allowed_file_extensions", [...new Set(items)]);
  } else if (target.type === "search") {
    const field = target.closest("[data-list]").dataset.list;
    inventory(field, current(), catalog[field]);
    return;
  } else return;
  refresh();
});

app.addEventListener("change", ({target}) => {
  if (target.type === "checkbox") {
    const box = target.closest("[data-list]");
    selectItems(box, "single");
    [...box.querySelectorAll("input[type=checkbox]")].find(x => x.value === target.value)?.focus({preventScroll:true});
  } else if (target.tagName === "SELECT") {
    if (!valid()) {
      for (const opt of target.options) opt.selected = opt.defaultSelected;
      return;
    }
    if (target.id === "mobile") {
      selected = target.value;
      expanded.clear();
    } else {
      const k = target.dataset.rule;
      if (target.value === "list") expanded.add(k);
      else expanded.delete(k);
      setList(k, target.value === "inherit" ? undefined : []);
    }
    render();
    app.querySelector(target.id ? "#mobile" : `[data-rule="${target.dataset.rule}"]`)?.focus({preventScroll:true});
  }
});

modal.addEventListener("cancel", e => { if (saving) e.preventDefault(); });
// Only the read-only preview can be dismissed by a backdrop click.
function onPreviewBackdrop(e) {
  if (e.target !== modal || !modal.querySelector(".preview-body")) return false;
  const {left, right, top, bottom} = modal.getBoundingClientRect();
  return e.clientX < left || e.clientX >= right || e.clientY < top || e.clientY >= bottom;
}
let backdropPressed = false;
modal.addEventListener("pointerdown", e => {
  backdropPressed = e.button === 0 && onPreviewBackdrop(e);
});
modal.addEventListener("click", e => {
  if (backdropPressed && onPreviewBackdrop(e)) modal.close();
  backdropPressed = false;
});
document.addEventListener("click", e => {
  const button = e.target.closest("[data-action]");
  if (!button || saving) return;
  const {action, i, key, value, name} = button.dataset;
  if (action === "close") return modal.close();
  if (["app","processes","schedule"].includes(action)) return changePage(action);
  if (action === "reload" && page !== "app") {
    const reload = () => { modal.close(); loadSettings(page); };
    if (!$(page).dataset.edited) return reload();
    return dialog(t("放弃本页未保存的修改？","Discard unsaved changes on this page?"), "", reload);
  }
  if (action === "reload" || action === "reset") {
    const apply = () => {
      modal.close();
      if (action === "reload") load();
      else reset();
    };
    if (!draft || (!dirty() && valid())) return apply();
    return dialog(t("放弃未保存的修改？", "Discard unsaved changes?"), "", apply);
  }
  if (!valid()) return;
  switch (action) {
    case "new": case "copy": case "rename": return edit(action);
    case "delete": return bindings(true);
    case "bind": return bindings();
    case "preview": return preview();
    case "save": return confirmSave();
    case "all": case "none": case "forget":
      return selectItems(button.closest("[data-list]"), action, name);
    case "choose": selected = draft.profiles[Number(i)].id; expanded.clear(); break;
    case "tab": tab = Number(i); break;
    case "toggle":
      if (value === "1") current().rules[key] = false;
      else delete current().rules[key];
      break;
    default: return;
  }
  render();
  const which = key ? `[data-key="${key}"][data-value="${value}"]` : `[data-i="${i}"]`;
  app.querySelector(`[data-action="${action}"]${which}`)?.focus({preventScroll:true});
});

sdk?.onContext?.(ctx => {
  if (ctx.locale && document.documentElement.lang !== ctx.locale) {
    document.documentElement.lang = ctx.locale;
    if (draft && !modal.open && valid()) render();
  }
});
load();
