import { esc, options, t } from "./fields.js";

const seconds = n => n / 1000;
const inherit = () => t("继承全局", "Inherit");
const off = () => t("关闭", "Off");
const custom = () => t("自定义", "Custom");
const summary = rule => rule.enabled
  ? t(`等 ${seconds(rule.wait_ms)} 秒 · 最多 ${seconds(rule.max_wait_ms)} 秒`,
      `${seconds(rule.wait_ms)} s delay · ${seconds(rule.max_wait_ms)} s limit`)
  : t("立即提交", "Send immediately");

function timing(rule, name) {
  const input = (key, label, max) => `<label>${label}
    <input type="number" name="${key}" min="0.1" step="0.1" required max="${max}"
      aria-label="${esc(name)} · ${label}" value="${seconds(rule[key])}"></label>`;
  return `<fieldset class="timing">
    ${input("wait_ms", t("等待时间（秒）","Delay (s)"),30)}
    ${input("max_wait_ms",t("累计上限（秒）","Limit (s)"),60)}
  </fieldset>`;
}

export function scheduleForm(state, catalog) {
  const global = t("全局默认","Global default");
  const active = new Set(catalog.configs.map(c=>c.id));
  const removed = Object.keys(state.overrides).filter(id=>!active.has(id));
  const rows = catalog.configs.map(({id,name})=>{
    const own = Object.hasOwn(state.overrides,id) ? state.overrides[id] : null;
    const mode = !own ? "inherit" : own.enabled ? "custom" : "off";
    return `<div class="row" data-config="${esc(id)}">
      <div><b>${esc(name)}</b><p class="effective"></p></div>
      <select aria-label="${esc(name)}">${options([["inherit",inherit()],["off",off()],["custom",custom()]],mode)}</select>
      ${timing(own ?? state.default,name)}</div>`;
  });
  return `<div class="schedule-body">
    <h2>${t("消息防抖", "Message debounce")}</h2>
    ${state.damaged ? `<div class="warn" role="alert">
      <p>${t("scheduling.json 已损坏，防抖已关闭。可在此重新配置，或在修复文件后重新载入。","scheduling.json is damaged. Debounce is off. Reconfigure it here or repair the file and reload.")}</p>
      <label><input type="checkbox" name="repair" required> ${t("保存时备份损坏的文件并用本页设置替换","Back up the damaged file and replace it with these settings on save")}</label>
    </div>` : ""}
    <p>${t("开启后，主聊天会在调用 agy 前短暂等待。AstrBot 在此期间追加消息时，重新计时，减少连发造成的进程重建。关闭后立即提交。","Wait briefly before sending a chat to agy. Follow-ups accepted by AstrBot restart the delay and can avoid process restarts. Turn off to submit immediately.")}</p>
    <section class="box">
      <div class="row" data-global>
        <div><b>${global}</b><p class="effective"></p></div>
        <label class="enable"><input type="checkbox" ${state.default.enabled?"checked":""}>${t("启用防抖","Enable debounce")}</label>
        ${timing(state.default,global)}
      </div>
    </section>
    <p>${t("累计上限从同一轮首次等待开始计算。到达上限后停止等待，已提交的请求仍可能被打断。图说和历史压缩不等待。","The limit runs from the first wait in a turn. Submitted requests can still be interrupted. Captions and history summaries skip this delay.")}</p>
    <h3>${t("按 AstrBot 配置文件设置","AstrBot configurations")}</h3>
    <p>${t("使用同一配置文件的群聊和私聊共享设置。新建或复制的配置文件默认继承全局。","Group and private chats using the same configuration share its settings. New and copied configurations inherit the global default.")}</p>
    <section class="box">${rows.join("") || `<div class="row">${t("暂无配置文件，使用全局默认。","No configurations. Global settings apply.")}</div>`}
      ${removed.map(id=>`<div class="row" data-removed="${esc(id)}"><div>${esc(id)}<p>${t("配置文件已不存在","Configuration unavailable")}</p></div>
        <label><input type="checkbox">${t("移除设置","Remove override")}</label></div>`).join("")}
    </section>
  </div>`;
}

export function setupSchedule(state) {
  const body = document.querySelector(".schedule-body");
  function readRule(row, mode) {
    const fields = row.querySelector("fieldset");
    fields.hidden = fields.disabled = mode !== "custom";
    const wait = fields.querySelector("[name=wait_ms]");
    const max = fields.querySelector("[name=max_wait_ms]");
    max.setCustomValidity(!fields.disabled && max.valueAsNumber < wait.valueAsNumber
      ? t("累计上限不能小于等待时间。","The limit must be at least the delay.") : "");
    if (fields.disabled) {
      const saved = row.hasAttribute("data-global") ? state.default : state.overrides[row.dataset.config];
      return {...(saved ?? state.default), enabled:false};
    }
    return {enabled:true, wait_ms:Math.round(wait.valueAsNumber*1000),
      max_wait_ms:Math.round(max.valueAsNumber*1000)};
  }
  function read() {
    const global = body.querySelector("[data-global]");
    const rule = readRule(global,global.querySelector("input").checked?"custom":"off");
    const overrides = Object.create(null);
    const describe = (row, value) => {
      row.querySelector(".effective").textContent = row.querySelector(":invalid")
        ? t("请检查时间范围","Check timing values") : summary(value);
    };
    describe(global,rule);
    for (const row of body.querySelectorAll("[data-config]")) {
      const mode = row.querySelector("select").value;
      const own = readRule(row,mode);
      if (mode !== "inherit") overrides[row.dataset.config] = own;
      describe(row, mode === "inherit" ? rule : own);
    }
    for (const row of body.querySelectorAll("[data-removed]")) {
      if (!row.querySelector("input").checked) overrides[row.dataset.removed] = state.overrides[row.dataset.removed];
    }
    return {revision:state.revision, generation:state.generation, default:rule, overrides,
      confirm_repair:body.querySelector("[name=repair]")?.checked ?? false};
  }
  body.oninput = body.onchange = read;
  read();
  return read;
}
