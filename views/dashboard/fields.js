const bridge=window.AstrBotPluginView;
export const t=(zh,en)=> (bridge?.getLocale?.() || document.documentElement.lang).startsWith("zh")?zh:en;
export const esc=s=>String(s).replaceAll("&","&amp;").replaceAll("<","&lt;")
  .replaceAll(">","&gt;").replaceAll('"',"&quot;").replaceAll("'","&#39;");
export const $=id=>document.getElementById(id);
export const btn=(key,label,style="link",attr="")=>
  `<button type="button" data-action="${key}" class="${style}" ${attr}>${label}</button>`;
export const options=(entries,current)=>entries.map(([key,name])=>
  `<option value="${esc(key)}" ${key===current?"selected":""}>${esc(name)}</option>`).join("");
export const icon=d=>`<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${d}"/></svg>`;
export const fields={
  search_web:["联网搜索","Web search","仅控制 agy 原生搜索","Native agy search only"],
  read_url:["网页读取","Web page access","直接读取链接内容","Open a link directly"],
  mcp_servers:["原生 MCP 服务","Native MCP servers","按服务选择，独立于 Bridge","Select servers independently of Bridge"],
  bridge_tools:["AstrBot Bridge 工具","AstrBot Bridge tools","群聊与私聊共用此名单，调用时仍需宿主授权","Shared across chats. Host checks still apply at call time."],
  enable_image_read:["图片理解","Images"],
  max_images_per_turn:["每轮图片数量","Images per turn",1,null,"", "enable_image_read"],
  enable_video_read:["视频读取","Video"],
  max_video_mb:["单个视频大小","Video size",1,200,"MiB","enable_video_read"],
  max_video_seconds:["单个视频时长","Video length",0,3600,"s","enable_video_read"],
  enable_audio_read:["音频读取","Audio"],
  max_audio_mb:["单个音频大小","Audio size",1,100,"MiB","enable_audio_read"],
  max_audio_seconds:["单个音频时长","Audio length",0,3600,"s","enable_audio_read"],
  enable_file_read:["文件读取","Files"],
  max_file_mb:["单个文件大小","File size",1,50,"MiB","enable_file_read"],
  allowed_file_extensions:["允许的文件格式","File formats",null,null,"","enable_file_read"],
  max_attachments_per_turn:["每轮非图片附件数量","Non-image attachments per turn",1,20,""]
};
export const nameOf=k=>t(...fields[k]);
export const listKeys=["bridge_tools","mcp_servers","allowed_file_extensions"];
export const inherit=()=>t("继承","Inherit");
export const deny=()=>t("禁止","Deny");

export function row(k,p) {
  const r=p.rules, value=r[k], [, ,lo,hi,unit,parent]=fields[k];
  const disabled=parent&&r[parent]===false?"disabled":"";
  let desc=typeof lo==="string"?t(lo,hi):"";
  let control="";
  if(typeof lo==="number"){
    desc=lo===0?t("0 表示本策略不额外限制时长","0 adds no duration limit"): "";
    control=`<label><input type="number" data-rule="${k}" aria-label="${nameOf(k)}" placeholder="${inherit()}"
      min="${lo}" ${hi?'max="'+hi+'"':""} step="1" value="${value??""}" ${disabled}> ${unit}</label>`;
  }else if(listKeys.includes(k)){
    const choice=value===undefined?"inherit":value.length?"list":p.expanded?.includes(k)?"list":"off";
    control=`<select data-rule="${k}" aria-label="${nameOf(k)}" ${disabled}>${options([
      ["inherit",inherit()],["off",deny()],["list",t("仅允许所选","Allow selected")]],choice)}</select>`;
    if(choice==="list"&&!disabled){
      if(k==="allowed_file_extensions"){
        control+=`<label class="wide">${t("扩展名用逗号分隔，留空禁止全部格式","Comma-separated extensions. Empty denies all.")}
          <input class="wide" data-ext aria-label="${nameOf(k)}" value="${esc(value.join(", "))}" placeholder="txt, md, pdf"></label>`;
      }else{
        control+=`<div class="catalog" data-list="${k}"><div class="actions">
          <input type="search" aria-label="${nameOf(k)}" placeholder="${t("搜索名称或来源","Search by name or source")}">
          ${btn("all",t("全选当前","Select visible"))}${btn("none",t("清空当前","Clear visible"))}</div>
          <div id="items-${k}"></div></div>`;
      }
    }
  }else{
    control=`<div class="switch" role="group" aria-label="${nameOf(k)}">${[inherit(),deny()].map((text,i)=>
      btn("toggle",text,"",`data-key="${k}" data-value="${i}" aria-pressed="${(value===false)===!!i}"`)).join("")}</div>`;
  }
  return `<div class="row"><div><b>${nameOf(k)}</b>${desc?"<p>"+desc+"</p>":""}</div>${control}</div>`;
}

export function inventory(k,profile,items){
  const target=$("items-"+k);
  if(!target)return;
  const q=target.parentElement.querySelector("input").value.trim().toLowerCase();
  const selected=profile.rules[k], groups=new Map(), unavailable=[];
  const entries=new Map(items.map(x=>[x.name,x]));
  for(const key of selected)if(!entries.has(key))entries.set(key,{name:key,missing:true});
  for(const x of entries.values()){
    const {name,source}=x, checked=selected.includes(name);
    const pin=profile.sources?.[k+":"+name];
    if(![name,source,pin].some(v=>v?.toLowerCase().includes(q)))continue;
    if(!x.available||pin&&pin!==source){
      const why=x.missing?t("暂未发现","Not found"):!source?t("来源冲突","Ambiguous origin"):
        pin&&pin!==source?t("来源变更，请移除旧记录","Source changed. Remove the old entry."):
        t("当前模型均未开放","Unavailable on all models");
      unavailable.push(`<div class="row item"><div>${esc(name)}<p>${esc(pin||source||"")} · ${why}</p></div>
        ${checked?btn("forget",t("移除记录","Remove"),"link",`data-name="${esc(name)}"`):""}</div>`);
      continue;
    }
    if(!groups.has(source))groups.set(source,[]);
    groups.get(source).push(`<label><input type="checkbox" value="${esc(name)}" ${checked?"checked":""}>${esc(name)}</label>`);
  }
  const open=target.querySelector("details")?.open;
  target.innerHTML=Array.from(groups,([source,els])=>
    `<div class="checks"><small>${esc(source)}</small>${els.join("")}</div>`).join("")||
    `<p>${t("没有匹配的可选项","No matching items")}</p>`;
  target.insertAdjacentHTML("beforeend",`<div class="count">${selected.length?t("已选择 ","Selected ")+selected.length:
    t("没有勾选，全部禁止","Nothing selected. All denied.")}</div>${unavailable.length?
    `<details ${open?"open":""}><summary>${t("当前不可用","Unavailable")} (${unavailable.length})</summary>${unavailable.join("")}</details>`:""}`);
}
