const app = document.getElementById("app");
const esc = s => (s == null ? "" : String(s)).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

// 「历史文案 / 归档版本」每行的元信息：类型 + 字数 + 时间（标题相同时靠它区分）
function histMetaHTML(w) {
  const isRaw = (w.note || "") === "原始品饮文案";
  const n = (w.body || "").replace(/\s/g, "").length;
  const t = (w.archived_at || w.created_at || "").slice(5, 16);
  const tag = isRaw ? '<b class="hm-raw">原文</b>'
                    : (w.archived_at ? '<b class="hm-arch">已归档</b>' : '<b class="hm-arch">旧版</b>');
  return `${tag} ${n} 字${t ? " · " + esc(t) : ""}`;
}

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) {
    const txt = await r.text();
    let msg = txt;
    try { const j = JSON.parse(txt); msg = j.error || j.message || txt; } catch (e) { /* 非 JSON 报错原文返回 */ }
    throw new Error(msg || ("HTTP " + r.status));
  }
  return r.json();
}

// 创建类请求：服务刚重启 / 连接抖一下（Failed to fetch 之类）自动重试一次，
// 免得「点了创建却报失败」——任务其实一个都没建成。
// 前端异常别静默：弹一条 toast（本地工具，宁可吵一点也别「点了没反应」）
window.addEventListener("error", (e) => {
  try { toast("⚠️ 前端报错：" + (e.message || "未知错误")); } catch (_) { /* 忽略 */ }
});
window.addEventListener("unhandledrejection", (e) => {
  const m = String((e.reason && (e.reason.message || e.reason)) || "");
  if (m) { try { toast("⚠️ 请求出错：" + m); } catch (_) { /* 忽略 */ } }
});

async function apiRetry(path, opts, tries = 2) {
  let lastErr;
  for (let i = 0; i < tries; i += 1) {
    try { return await api(path, opts); }
    catch (e) {
      lastErr = e;
      const netish = /Failed to fetch|NetworkError|load failed|connection|ECONNREFUSED|502|503|504/i
        .test(String(e && e.message || ""));
      if (!netish || i === tries - 1) throw e;
      await new Promise(r => setTimeout(r, 900));
    }
  }
  throw lastErr;
}

async function copyTextFromEl(el) {
  const title = el.dataset.title || "", body = el.dataset.body || "";
  const text = (title ? title + "\n\n" : "") + body;
  try { await navigator.clipboard.writeText(text); toast("✅ 文案已复制"); }
  catch (e) { alert("复制文案失败：" + (e.message || e)); }
}
async function copyImageFromEl(el) {
  try {
    const blob = await (await fetch(el.dataset.url)).blob();
    const type = blob.type || "image/png";
    await navigator.clipboard.write([new ClipboardItem({ [type]: blob })]);
    toast("✅ 图片已复制");
  } catch (e) { alert("复制图片失败：" + (e.message || e)); }
}
function toast(msg) {
  let t = document.getElementById("toast");
  if (!t) { t = document.createElement("div"); t.id = "toast"; document.body.appendChild(t); }
  t.textContent = msg; t.className = "show";
  clearTimeout(t._h); t._h = setTimeout(() => t.className = "", 1600);
}
function openLightbox(url, name, path) {
  const m = document.getElementById("modal");
  m.innerHTML = `<div class="lightbox-backdrop" onclick="closeLightbox()"></div>
    <div class="lightbox" onclick="event.stopPropagation()">
      <button class="lightbox-close" onclick="closeLightbox()">✕</button>
      <div class="lightbox-head">${esc(name || "")}</div>
      <img src="${esc(url)}" alt="">
      ${path ? `<div class="lightbox-path">
        <div class="path-label">本地文件路径</div>
        <code class="path-val">${esc(path)}</code>
        <button class="btn mini" id="copy-path">📋 复制路径</button>
      </div>` : ""}
    </div>`;
  m.classList.remove("hidden");
  document.addEventListener("keydown", lightboxEsc);
  const cp = m.querySelector("#copy-path");
  if (cp) cp.onclick = async () => {
    try { await navigator.clipboard.writeText(path); toast("✅ 路径已复制"); }
    catch (e) { alert("复制路径失败：" + (e.message || e)); }
  };
}
function closeLightbox() {
  const m = document.getElementById("modal");
  m.classList.add("hidden"); m.innerHTML = "";
  document.removeEventListener("keydown", lightboxEsc);
}
function lightboxEsc(e) { if (e.key === "Escape") closeLightbox(); }

// 商品库的图（结果行小图 / 已关联卡片的大图）都带 data-url|name|path，统一在这里点开放大
document.addEventListener("click", e => {
  const btn = e.target.closest && e.target.closest(".prod-bottle");
  if (btn) { useProductAsBottle(btn); return; }
  const el = e.target.closest && e.target.closest(".prod-shot, .prod-thumb[data-url]");
  if (el) openLightbox(el.dataset.url, el.dataset.name, el.dataset.path);
});

// 把商品库的某张图复制进工作区，绑成生图的酒主体图（参考图）
async function useProductAsBottle(btn) {
  const tid = +btn.dataset.tid;         // 必须转成数字：renderTask 用 === 比路由，字符串会被静默丢弃
  if (!confirm("把这张商品库的图复制进该内容ID工作区，并设为「酒主体图」（生图参考图）？")) return;
  btn.disabled = true;
  const was = btn.textContent;
  btn.textContent = "绑定中…";
  try {
    const r = await api(`/api/tasks/${tid}/bottle-from-product`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ product_id: +btn.dataset.pid, key: btn.dataset.key }),
    });
    toast(`✅ 已用商品库的「${r.source.file}」当酒主体图（已复制进工作区）`);
    if (btn.dataset.lock === "1") {                 // 实拍场景里的按钮：顺手锁定来源
      await lockSceneSource(tid, { kind: "product", name: r.source.file, path: r.bottle_image }, { silentRender: true });
    }
    renderTask(tid);
  } catch (e) {
    alert("绑定失败：" + (e.message || e));
    btn.disabled = false; btn.textContent = was;
  }
}
// 锁定「这张封面用的来源图」：把它的文件路径记进 brief.locked_source，
// 成品 tab 的标题上方会显示这条路径，方便一键复制。
// 成品 tab：「🔍 校验文章真实性」——抽文中数据 → 对权威参数 → 出疑问点
function wireFinalVerify(tid) {
  const box = app.querySelector(`.finale-verify[data-verify="${tid}"]`) || app.querySelector(".finale-verify");
  const btn = document.querySelector("#fv-run");
  if (!btn) return;
  btn.onclick = async () => {
    if (btn.dataset.busy === "1") return;
    const st = document.querySelector("#fv-status");
    const setSt = (text, err) => {
      if (!st) return;
      st.className = "sem-status" + (err ? " error" : "");
      st.textContent = text || "";
    };
    btn.dataset.busy = "1"; btn.disabled = true;
    setSt("已提交，正在逐条比对文中数据…  0s");
    let jobId;
    try {
      const r = await api(`/api/tasks/${tid}/verify-final`, { method: "POST" });
      jobId = r.job_id;
    } catch (e) {
      setSt("触发失败：" + (e.message || e), true);
      btn.dataset.busy = "0"; btn.disabled = false;
      return;
    }
    const t0 = Date.now();
    const poll = async () => {
      let s;
      try { s = await api(`/api/verify-final/${jobId}`); }
      catch (e) { setSt("查询失败：" + (e.message || e), true); btn.dataset.busy = "0"; btn.disabled = false; return; }
      const secs = Math.round((Date.now() - t0) / 1000);
      if (s.partial && routeTaskId() === tid && !window.__fvPartialShown) {
        window.__fvPartialShown = true;             // 本地核对一出来就先刷一次，别让人干等模型
        renderTask(tid, true);
      }
      if (s.status === "done") {
        const verdict = s.verdict === "verified" ? "全部对得上" : `${s.doubts} 个疑问点`;
        toast(`🔍 校验完成：通过 ${s.passed} 项 · ${verdict}`);
        btn.dataset.busy = "0"; btn.disabled = false;
        if (routeTaskId() === tid) renderTask(tid, true);   // 重绘成品 tab（标签会变成已校验/待确认）
        return;
      }
      if (s.status === "error") {
        setSt("校验失败：" + (s.message || "未知原因"), true);
        btn.dataset.busy = "0"; btn.disabled = false;
        return;
      }
      setSt(`${s.stage || "校验中…"}  ${secs}s`);
      setTimeout(poll, 2500);
    };
    poll();
  };
}

// 成品 tab：点封面候选 → 直接设为正式封面（和实拍场景 tab 的「📌 设为正式封面」同一个接口）
async function useSceneCover(tid, mid, btn) {
  if (!tid || !mid) return;
  if (btn && btn.dataset.busy === "1") return;
  if (btn) { btn.dataset.busy = "1"; btn.classList.add("busy"); }
  try {
    await api(`/api/tasks/${tid}/scene/use/${mid}`, { method: "POST" });
    toast("📌 已换成这张封面");
    if (routeTaskId() === tid) renderTask(tid, true);
  } catch (e) {
    toast("换封面失败：" + (e.message || e));
    if (btn) { btn.dataset.busy = "0"; btn.classList.remove("busy"); }
  }
}

// 成品 tab 上「复制封面来源路径」
async function copyLockedPath(btn) {
  const path = (btn.closest(".finale-lock") || {}).dataset?.lockPath || btn.dataset.path || "";
  const name = baseNameOf(path);                     // 只复制文件名，不带目录
  try { await navigator.clipboard.writeText(name); toast("📋 已复制文件名：" + name); }
  catch (e) { toast("复制失败：" + (e.message || e)); }
}

async function lockSceneSource(tid, src, opts) {
  const o = opts || {};
  if (!src || !src.path) return;
  try {
    const r = await api(`/api/tasks/${tid}/scene/lock-source`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind: src.kind || "asset", name: src.name || "", path: src.path }),
    });
    toast(`📌 已锁定来源：${(r.locked_source || {}).name || src.name || ""}`);
    if (!o.silentRender && routeTaskId() === tid) renderTask(tid, true);
  } catch (e) {
    toast("锁定失败：" + (e.message || e));
  }
}

function openTextModal(name, text) {
  const m = document.getElementById("modal");
  m.innerHTML = `<div class="lightbox-backdrop" onclick="closeLightbox()"></div>
    <div class="lightbox lightbox-text" onclick="event.stopPropagation()">
      <button class="lightbox-close" onclick="closeLightbox()">✕</button>
      <div class="lightbox-head">${esc(name || "全文")}</div>
      <div class="lightbox-body">${esc(text || "")}</div>
    </div>`;
  m.classList.remove("hidden");
  document.addEventListener("keydown", lightboxEsc);
}
function openEditModal(mid, title, body, tid) {
  const m = document.getElementById("modal");
  m.innerHTML = `<div class="lightbox-backdrop" onclick="closeLightbox()"></div>
    <div class="lightbox lightbox-edit" onclick="event.stopPropagation()">
      <button class="lightbox-close" onclick="closeLightbox()">✕</button>
      <div class="lightbox-head">编辑素材</div>
      <label class="edit-label">标题</label>
      <input class="edit-title-input" value="${esc(title || "")}">
      <label class="edit-label">正文</label>
      <textarea class="edit-body-box">${esc(body || "")}</textarea>
      <div class="edit-actions">
        <button class="btn primary" id="edit-save">保存</button>
        <button class="btn" id="edit-cancel">取消</button>
      </div>
    </div>`;
  m.classList.remove("hidden");
  document.addEventListener("keydown", lightboxEsc);
  m.querySelector("#edit-save").onclick = async () => {
    try {
      await api(`/api/materials/${mid}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: m.querySelector(".edit-title-input").value, body: m.querySelector(".edit-body-box").value }) });
      toast("✅ 已保存"); closeLightbox(); renderTask(tid);
    } catch (e) { alert("保存失败：" + (e.message || e)); }
  };
  m.querySelector("#edit-cancel").onclick = closeLightbox;
}

// ==========================================================================
// C9 · 新建任务入口：上传品饮文案 + 图片 → 自动建任务 → 内容分析创作
// ==========================================================================
const SEC_LABEL_CN = { title: "标题", story: "故事", distillery: "酒厂", params: "参数", flavor: "风味", summary: "总结" };

// 分析任务轮询：resolve(statusObj)，status 为 done | error
function watchAnalyze(jobId, onTick) {
  return new Promise(resolve => {
    const t0 = Date.now();
    const tick = async () => {
      let s;
      try { s = await api(`/api/analyze/${jobId}`); }
      catch (e) { resolve({ status: "error", message: "查询失败：" + (e.message || e) }); return; }
      if (s.status === "done" || s.status === "error") { resolve(s); return; }
      if (onTick) onTick(s, Math.round((Date.now() - t0) / 1000));
      setTimeout(tick, 2500);
    };
    tick();
  });
}

// 便签链接转写任务轮询：status 为 done | error
function watchNoteIntake(jobId, onTick) {
  return new Promise(resolve => {
    const t0 = Date.now();
    const tick = async () => {
      let s;
      try { s = await api(`/api/intake/note/${jobId}`); }
      catch (e) { resolve({ status: "error", message: "查询失败：" + (e.message || e) }); return; }
      if (s.status === "done" || s.status === "error") { resolve(s); return; }
      if (onTick) onTick(s, Math.round((Date.now() - t0) / 1000));
      setTimeout(tick, 2500);
    };
    tick();
  });
}

// 飞书妙记 intake job 轮询
function watchFeishuIntake(jobId, onTick) {
  return new Promise(resolve => {
    const t0 = Date.now();
    const tick = async () => {
      let s;
      try { s = await api(`/api/intake/feishu/${jobId}`); }
      catch (e) { resolve({ status: "error", message: "查询失败：" + (e.message || e) }); return; }
      if (s.status === "done" || s.status === "error") { resolve(s); return; }
      if (onTick) onTick(s, Math.round((Date.now() - t0) / 1000));
      setTimeout(tick, 2000);
    };
    tick();
  });
}

// 「只取料」job 轮询（批量导入后取酒标图那一步；不转写）
function watchPrefetch(jobId, onTick) {
  return new Promise(resolve => {
    const t0 = Date.now();
    const tick = async () => {
      let s;
      try { s = await api(`/api/intake/prefetch/${jobId}`); }
      catch (e) { resolve({ status: "error", message: "查询失败：" + (e.message || e) }); return; }
      if (s.status === "done" || s.status === "error") { resolve(s); return; }
      if (onTick) onTick(s, Math.round((Date.now() - t0) / 1000));
      setTimeout(tick, 2000);
    };
    tick();
  });
}

function analyzeDoneText(s) {
  const secs = Object.entries(s.sections || {}).map(([k, n]) => `${SEC_LABEL_CN[k] || k} ${n}`).join(" · ");
  return `✅ 已生成 ${s.candidates} 条候选（${secs}）· 封面物料自动填 ${(s.brief_filled || []).length} 项`
    + (s.rel_path ? ` · 报告已存档 ${s.rel_path}` : "");
}

// 飞书妙记列表：**进页面时拉一次**（boot 时），之后整个页面生命周期都用这一份；
// 想重新拉就刷新页面（或弹窗里点「🔄 刷新」强制重读）。
let feishuMinutesCache = { at: 0, items: [], error: "", loading: false };

let intakeFiles = [];
let intakeBottle = 0;
let intakeProduct = null;      // 新建任务时选的商品库商品（参数即权威，转写稿校对也拿它当参考）

// 便签链接输入框：一条一行（回车分隔）；顺手兼容粘贴成一整行、用逗号/分号/空白隔开的情况。
// 常见脏数据也吃掉：分享时带上的标题文字、缺 https:// 的裸链接、链接后面的标点。
function parseNoteUrls(text) {
  const raw = String(text || "")
    .replace(/[（(][^）)]*[）)]/g, " ")                 // 中文括注（「（分享自…）」这类）先去掉
    .split(/[\r\n,，;；、\s]+/).map(part => part.trim()).filter(Boolean);
  const out = [];
  raw.forEach(part => {
    const m = part.match(/https?:\/\/\S+/i);
    if (m) { out.push(m[0].replace(/[）)\]】。，、；:："'”’>]+$/, "")); return; }
    // 没有协议头的裸链接：notes.realme.com/s/xxx / www.xxx.com/… 这类补上 https://
    const bare = part.match(/^((?:[a-z0-9-]+\.)+[a-z]{2,}(?:\/\S*)?)$/i);
    if (bare) out.push("https://" + bare[1]);
  });
  return [...new Set(out)];
}

function shortUrl(url) {
  const text = String(url || "");
  try {
    const parsed = new URL(text);
    return `${parsed.host}${parsed.pathname}`.slice(0, 46);
  } catch (e) {
    return text.slice(0, 46);
  }
}

// 新建任务建好后：关掉弹窗、回到列表（在详情页点时也回列表，不然看不到新任务）
function afterCreateGoList() {
  closeLightbox();
  homeTab = "draft";
  if (location.hash && location.hash !== "#" && location.hash !== "#/") location.hash = "#/";
  else renderHome(true);
}

function openIntakeModal() {
  const m = document.getElementById("modal");
  intakeFiles = [];
  intakeBottle = 0;
  intakeProduct = null;
  m.innerHTML = `<div class="lightbox-backdrop" onclick="closeLightbox()"></div>
    <div class="lightbox lightbox-intake" onclick="event.stopPropagation()">
      <button class="lightbox-close" onclick="closeLightbox()">✕</button>
      <div class="lightbox-head">＋ 新建任务 · 上传品饮文案与图片</div>
      <div class="intake-body">
        <label class="edit-label">录音来源<span class="opt">二选一；选了飞书就从你的妙记里挑一条录音</span></label>
        <div class="intake-source-pick">
          <button type="button" class="btn mini" id="ik-src-note">🔗 便签 / 录音链接</button>
          <button type="button" class="btn mini" id="ik-src-feishu">🎙 飞书录音（妙记）</button>
        </div>
        <div id="ik-feishu-box" class="hidden">
          <div class="intake-hint" id="ik-feishu-hint">正在读取你的飞书妙记…</div>
          <div class="prod-search">
            <select class="edit-title-input" id="ik-feishu-select"><option value="">（还没有读到录音）</option></select>
            <button class="btn" id="ik-feishu-reload" type="button" title="重新读取飞书妙记列表">🔄 刷新</button>
          </div>
          <div class="intake-hint">妙记里已经自带转写，所以这条路**不跑本地 ASR**：选中后直接把妙记转写当原文，再做校对 + 初步整理。</div>
        </div>
        <div id="ik-note-box">
        <label class="edit-label">便签 / 录音链接<span class="opt">选填 · 填了就自动取录音转写成文案；<b>支持多条：一条一行，回车分隔，会并发各建一个任务</b></span></label>
        <textarea class="edit-body-box" id="ik-note" rows="3"
          placeholder="https://notes.realme.com/s/…&#10;https://notes.realme.com/s/…&#10;（一条一行，回车分隔；也可以直接粘贴一串链接，会自动拆开）"></textarea>
        <div class="intake-hint" id="ik-note-hint"></div>
        <label class="intake-auto">
          <input type="checkbox" id="ik-defer">
          先只建任务、不开始转写<b>（多条链接默认勾上）</b>：去任务列表逐条绑定酒款，再点「▶ 开始转写」
        </label>
        </div>

        <label class="edit-label">酒款名称<span class="opt">选填 · 留空则由模型从文案里识别并回填</span></label>
        <input class="edit-title-input" id="ik-name" placeholder="例：Linkwood 10yo/2014 Red Cask Co.">

        <label class="edit-label">关联商品库商品<span class="opt">选填 · 关联后：任务参数以商品库为准，转写稿的纠错也拿它当参考</span></label>
        <div id="ik-prod-box"></div>

        <label class="edit-label">品饮文案<span class="req">*</span><span class="opt">口述整理稿 / 品饮笔记都行，原文越全，候选越好</span></label>
        <textarea class="edit-body-box" id="ik-copy" rows="10"
          placeholder="把品饮过程、风味观察、参数（年份 / 桶型 / 酒精度 / 瓶数）粘进来…"></textarea>

        <label class="edit-label">酒款图片<span class="opt">可多选、可拖进来；点选其中一张作为生图主体图</span></label>
        <div class="intake-drop">
          <input type="file" id="ik-files" accept="image/*" multiple hidden>
          <button class="btn mini" id="ik-pick">＋ 选择图片</button>
          <span class="intake-hint" id="ik-hint">未选择（也可把图片拖到这个框里）</span>
        </div>
        <div class="intake-thumbs" id="ik-thumbs"></div>

        <label class="intake-auto">
          <input type="checkbox" id="ik-research" checked>
          先做风味调研（默认开，约 1–2 分钟）——仅在勾了「自动做内容分析创作」时生效
        </label>

        <label class="intake-auto">
          <input type="checkbox" id="ik-auto">
          顺便做内容分析创作：六段候选文案（各 2–4 条）+ 自动填好封面物料，约 1–3 分钟
          <b>（默认不勾：转写完成就停下，等你确认酒款后再点）</b>
        </label>

        <div class="intake-status" id="ik-status"></div>
        <div class="edit-actions">
          <button class="btn" id="ik-cancel">取消</button>
          <button class="btn primary" id="ik-submit">创建任务</button>
        </div>
      </div>
    </div>`;
  m.classList.remove("hidden");
  document.addEventListener("keydown", lightboxEsc);

  const q = s => m.querySelector(s);
  const statusEl = q("#ik-status");
  const submitBtn = q("#ik-submit");
  const setStatus = (text, isErr) => {
    statusEl.className = "intake-status" + (isErr ? " error" : "");
    statusEl.textContent = text || "";
  };

  const filesEl = q("#ik-files");

  // 商品库选择器：与详情页同一个搜索接口，选中即「参数以商品库为准」
  const drawProduct = () => {
    const box = q("#ik-prod-box");
    if (!box) return;
    if (intakeProduct) {
      box.innerHTML = `<div class="prod-linked">
        <div class="prod-head">✅ 已选商品 #${intakeProduct.id}：<b>${esc(intakeProduct.name || "")}</b>
          <button class="btn mini danger" id="ik-prod-clear">取消选择</button></div>
        ${productShotsHTML(intakeProduct)}
        <pre class="tr-proof">${esc(intakeProduct.facts || "")}</pre>
      </div>`;
      q("#ik-prod-clear").onclick = () => { intakeProduct = null; drawProduct(); };
      return;
    }
    box.innerHTML = `<div class="prod-picker">
      <div class="prod-search">
        <input class="edit-title-input" id="ik-prod-q" placeholder="搜商品库：酒款名 / 酒厂 / 商品编码 / WB 号">
        <button class="btn" id="ik-prod-find">🔍 搜索</button>
        <span class="sem-status" id="ik-prod-status"></span>
      </div>
      <div id="ik-prod-results"></div>
    </div>`;
    const setSt = (t, err) => {
      const el = q("#ik-prod-status");
      if (el) { el.className = "sem-status" + (err ? " error" : ""); el.textContent = t || ""; }
    };
    const search = async () => {
      setSt("搜索中…");
      let r;
      try { r = await api(`/api/products?q=${encodeURIComponent(((q("#ik-prod-q") || {}).value || "").trim())}`); }
      catch (e) { setSt("搜索失败：" + (e.message || e), true); return; }
      const res = q("#ik-prod-results");
      if (!res) return;
      if (!r.items || !r.items.length) {
        res.innerHTML = `<div class="no-cards">没搜到商品（换个关键词，或用商品编码 / WB 号）</div>`;
        setSt("");
        return;
      }
      res.innerHTML = r.items.map(prodRowHTML).join("");
      setSt(`找到 ${r.items.length} 条，点「关联」把它绑到这条新任务上`);
      res.querySelectorAll("[data-link]").forEach(b => b.onclick = () => {
        intakeProduct = r.items.find(x => String(x.id) === b.dataset.link) || null;
        if (intakeProduct) q("#ik-name").value = intakeProduct.name || "";   // 商品名就是权威酒款名
        drawProduct();
      });
    };
    q("#ik-prod-find").onclick = search;
    q("#ik-prod-q").onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); search(); } };
  };
  drawProduct();

  const drawThumbs = () => {
    q("#ik-hint").textContent = intakeFiles.length
      ? `已选 ${intakeFiles.length} 张 · 主体图：第 ${intakeBottle + 1} 张` : "未选择（也可把图片拖到这个框里）";
    q("#ik-thumbs").innerHTML = intakeFiles.map((f, i) => `
      <button class="intake-thumb ${i === intakeBottle ? "sel" : ""}" data-i="${i}" title="${esc(f.name)}">
        <img src="${URL.createObjectURL(f)}" alt="">
        <span>${i === intakeBottle ? "★ 主体图" : esc(f.name.slice(0, 14))}</span>
      </button>`).join("");
    q("#ik-thumbs").querySelectorAll(".intake-thumb").forEach(b => b.onclick = () => {
      intakeBottle = +b.dataset.i; drawThumbs();
    });
  };
  const takeFiles = list => {
    const add = [...list].filter(f => f && f.type.startsWith("image/"));
    if (add.length) intakeFiles = intakeFiles.concat(add);
    drawThumbs();
  };
  q("#ik-pick").onclick = () => filesEl.click();
  filesEl.onchange = () => { takeFiles(filesEl.files); filesEl.value = ""; };
  const drop = m.querySelector(".intake-drop");
  ["dragover", "dragenter"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add("over"); }));
  ["dragleave", "drop"].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove("over"); }));
  drop.addEventListener("drop", e => takeFiles(e.dataTransfer.files));

  q("#ik-cancel").onclick = closeLightbox;

  const gotoTask = tid => { closeLightbox(); location.hash = `#/task/${tid}`; renderTask(tid); };

  submitBtn.onclick = async () => {
    if (submitBtn.dataset.busy === "1") return;
    try {
      await submitIntake();
    } catch (e) {
      // 兜底：前端异常也要看得见（弹窗可能已经被关掉，所以同时用 toast + console）
      console.error("[新建任务] 前端异常", e);
      try { toast("⚠️ 新建任务失败：" + ((e && e.message) || e)); } catch (_) { /* 忽略 */ }
      setStatus("创建失败（前端报错）：" + ((e && e.message) || e), true);
      submitBtn.dataset.busy = "0"; submitBtn.disabled = false; submitBtn.textContent = "创建任务";
    }
  };

  async function submitIntake() {
    // ★ 所有弹窗里的值**先取出来**：后面「建好就关弹窗」会把 DOM 清掉，q() 就取不到了
    const name = q("#ik-name").value.trim();
    const copy = q("#ik-copy").value.trim();
    const auto = q("#ik-auto").checked;
    const wantsResearch = q("#ik-research").checked;
    const wantsDefer = q("#ik-defer").checked;
    const noteUrls = parseNoteUrls(q("#ik-note").value);

    // ── 飞书录音（妙记）：选中一条 → 建任务 + 用妙记转写当原文 ──
    if (intakeSource === "feishu") {
      const token = (q("#ik-feishu-select") || {}).value || "";
      const opt = q("#ik-feishu-select")?.selectedOptions?.[0];
      if (!token) return setStatus("先在下面选一条飞书录音", true);
      const minuteTitle = opt ? (opt.dataset.title || opt.textContent.split(" · ")[0]) : "";
      submitBtn.dataset.busy = "1";
      submitBtn.disabled = true;
      submitBtn.textContent = "建任务中…";
      setStatus(`正在建任务并取《${minuteTitle}》的妙记转写…`);
      let r;
      try {
        r = await api("/api/intake/feishu", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ minute_token: token, title: minuteTitle }),
        });
      } catch (e) {
        setStatus("建任务失败：" + (e.message || e), true);
        submitBtn.dataset.busy = "0"; submitBtn.disabled = false; submitBtn.textContent = "创建任务";
        return;
      }
      const seq0 = NAV_SEQ;
      const done = await watchFeishuIntake(r.job_id, (st, secs) => {
        setStatus(`${st.stage || "取妙记转写…"}  ${secs}s`);
      });
      submitBtn.dataset.busy = "0"; submitBtn.disabled = false;
      if (done.status === "done") {
        afterCreateGoList();
        toast(`✅ 已建任务 ${r.content_id}：妙记转写 ${done.chars} 字已入库，正在校对 + 自动整理`);
        bgSettle(r.task_id, "", seq0);
      } else {
        setStatus("失败：" + (done.message || "未知原因"), true);
        submitBtn.textContent = "创建任务";
      }
      return;
    }

    // ── 便签链接：一条或多条都走这里；多条**并发**（最多 3 条同时转写），各建各的任务 ──
    if (noteUrls.length) {
      const bad = noteUrls.filter(u => !/^https?:\/\//i.test(u));
      if (bad.length) return setStatus(`这几条认不出链接（要 http(s):// 开头，或 notes.realme.com/s/… 这种域名开头的）：`
        + `${bad.slice(0, 3).join("、")}${bad.length > 3 ? " …" : ""}`, true);

      // 第 1 步：只建任务壳、不转写（批量时绑酒款要逐条人工确认，先转写等于白转）
      if (wantsDefer) {
        submitBtn.dataset.busy = "1";
        submitBtn.disabled = true;
        submitBtn.textContent = "建任务…";
        setStatus(`正在建 ${noteUrls.length} 个待转写任务…`);
        let r;
        try {
          r = await apiRetry("/api/intake/note/prepare", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ urls: noteUrls, name,
                                   product_id: intakeProduct ? intakeProduct.id : 0 }),
          });
        } catch (e) {
          const net = /Failed to fetch|NetworkError|load failed|502|503|504/i.test(String(e.message || ""));
          setStatus((net ? "连不上后台服务（可能刚重启）：" : "建任务失败：") + (e.message || e)
            + (net ? "\n等 2 秒再点一次「创建任务」就行，链接不会丢。" : ""), true);
          submitBtn.dataset.busy = "0"; submitBtn.disabled = false; submitBtn.textContent = "创建任务";
          return;
        }
        const created = (r.items || []).filter(it => !it.error && !it.existing);
        const prefetchJobs = created.filter(it => it.prefetch_job_id);
        const errs = (r.items || []).filter(it => it.error);

        // 建好就关弹窗：任务已经在列表里了，取酒标图在后台继续，取到会提示
        afterCreateGoList();
        toast(`✅ 已建 ${r.created} 个待转写任务`
          + (r.skipped ? `，${r.skipped} 条链接已有任务、跳过没重复建` : "")
          + `（正在取酒标图，取好后卡片上直接显示）`);
        if (errs.length) setTimeout(() => toast(`⚠️ ${errs.length} 条链接没建成：${errs[0].error}`), 2400);

        // 取料进度：只更新 toast / 列表，不再占用弹窗
        let pics = 0, failed = 0;
        await Promise.all(prefetchJobs.map(async (it) => {
          const done = await watchPrefetch(it.prefetch_job_id);
          if (done.status === "done") pics += done.images || 0;
          else failed += 1;
          if (onListRoute()) renderHome(true);
        }));
        if (prefetchJobs.length) {
          toast(`🖼 取图完成：${pics} 张酒标图`
            + (failed ? `，${failed} 条失败（卡片上点「🖼 取图」重试）` : "")
            + `。认好酒款点「🎯 绑定酒款」→「▶ 开始转写」`);
        }
        return;
      }

      submitBtn.dataset.busy = "1";
      submitBtn.disabled = true;
      submitBtn.textContent = noteUrls.length > 1 ? `并发创建 ${noteUrls.length} 条…` : "转写中…";

      const jobs = new Map(noteUrls.map(url => [url, { url, state: "排队中", text: "排队中" }]));
      const drawJobs = () => {
        const rows = [...jobs.values()].map((job, i) => {
          const icon = job.state === "done" ? "✅" : job.state === "error" ? "❌" : job.state === "running" ? "⏳" : "•";
          return `${icon} ${i + 1}. ${esc(shortUrl(job.url))} — ${esc(job.text || "")}`;
        });
        setStatus(rows.join("\n") + (jobs.size > 1 ? `\n（最多 3 条同时跑；单条录音通常 1–3 分钟）` : ""));
      };
      drawJobs();
      // 提交后立刻关掉弹窗：转写进度看任务列表里的「转写中」徽标，跑完会 toast 汇报
      afterCreateGoList();

      const sharedSeq = NAV_SEQ;                   // 记下「发起时」的路由序号
      const one = async (url) => {
        const job = jobs.get(url);
        job.state = "running";
        job.text = "启动转写…";
        drawJobs();
        let started;
        try {
          started = await api("/api/intake/note", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ note_url: url, name, copy_text: copy,
                                   product_id: intakeProduct ? intakeProduct.id : 0,
                                   auto_analyze: auto ? "1" : "0",
                                   research: wantsResearch ? "1" : "0" }),
          });
        } catch (e) {
          job.state = "error"; job.text = "启动转写失败：" + (e.message || e); drawJobs();
          return job;
        }
        if (started.reused) job.text = "接上已有转写进度…";
        const done = await watchNoteIntake(started.job_id, (st, secs) => {
          job.text = `${st.stage || "处理中"}  ${secs}s`;
          drawJobs();
        });
        if (done.status !== "done") {
          job.state = "error";
          job.text = `转写没成功：${done.message || "未知原因"}`;
          drawJobs();
          return job;
        }
        job.contentId = done.content_id;
        job.taskId = done.task_id;
        job.text = `任务 ${done.content_id} 已建 · 转写 ${done.chars} 字${(done.matched || {}).name ? ` · 匹配 ${done.matched.name}` : " · 未匹配到酒款"}`;
        job.state = "done";
        drawJobs();
        if (!done.analyze_job_id) {
          if (done.analyze_skipped) { job.text += `（${done.analyze_skipped}）`; drawJobs(); }
          return job;
        }
        job.state = "running";
        job.text += " · 正在写六段候选…";
        drawJobs();
        const ana = await watchAnalyze(done.analyze_job_id, (st, secs) => {
          job.text = `任务 ${done.content_id} 已建，分析创作中 ${secs}s`;
          drawJobs();
        });
        if (ana.status === "done") { job.text = `${done.content_id} · ${analyzeDoneText(ana)}`; job.state = "done"; }
        else { job.state = "error"; job.text = `${done.content_id} 已建，但分析没做完（可到详情页重跑）`; }
        drawJobs();
        return job;
      };

      // 并发池：最多 3 条同时跑，剩下的排队
      const CONCURRENCY = 3;
      const queue = [...noteUrls];
      await Promise.all(Array.from({ length: Math.min(CONCURRENCY, queue.length) }, async () => {
        while (queue.length) {
          const url = queue.shift();
          try { await one(url); } catch (e) {
            const job = jobs.get(url);
            job.state = "error"; job.text = "出错：" + (e.message || e); drawJobs();
          }
        }
      }));

      const okJobs = [...jobs.values()].filter(job => job.state === "done");
      const failed = [...jobs.values()].filter(job => job.state !== "done");
      toast(`✅ ${okJobs.length}/${jobs.size} 条任务已建${failed.length ? `，${failed.length} 条失败` : ""}`);
      if (okJobs.length === 1 && !failed.length) {
        // 只建了一条：保持老习惯，直接跳进那条任务
        bgSettle(okJobs[0].taskId, `✅ ${okJobs[0].contentId} 已建好`, sharedSeq);
        if (sharedSeq === NAV_SEQ) return;
      }
      refreshHomeActivity();
      if (failed.length) {
        setTimeout(() => toast(`⚠️ ${failed.length} 条没转成：`
          + failed.slice(0, 2).map(job => shortUrl(job.url)).join("、")
          + `（要重试就把这几条链接重新贴一次「＋ 新建任务」）`), 1200);
      }
      return;
    }

    if (!copy && !intakeFiles.length) return setStatus("品饮文案、图片、便签链接至少要有一样", true);
    if (auto && !copy) return setStatus("勾了「自动内容分析创作」就要填品饮文案；只想收图请取消勾选", true);

    const fd = new FormData();
    fd.append("name", name);
    fd.append("copy_text", copy);
    fd.append("auto_analyze", auto ? "1" : "0");
    fd.append("bottle_index", String(intakeBottle));
    fd.append("product_id", String(intakeProduct ? intakeProduct.id : 0));
    fd.append("research", wantsResearch ? "1" : "0");
    intakeFiles.forEach(f => fd.append("files", f));

    submitBtn.dataset.busy = "1";
    submitBtn.disabled = true;
    submitBtn.textContent = "创建中…";
    setStatus("正在建任务、收图、存档原文…");
    let res;
    try {
      res = await apiRetry("/api/intake", { method: "POST", body: fd });
    } catch (e) {
      const net = /Failed to fetch|NetworkError|load failed|502|503|504/i.test(String(e.message || ""));
      setStatus((net ? "连不上后台服务（可能刚重启）：" : "创建失败：") + (e.message || e)
        + (net ? "\n等 2 秒再点一次「创建任务」，填的内容都还在。" : ""), true);
      submitBtn.dataset.busy = "0"; submitBtn.disabled = false; submitBtn.textContent = "创建任务";
      return;
    }
    const seqShared = NAV_SEQ;                    // 记下「发起时」的路由序号
    // 建好就关弹窗（任务已经在列表里了），后面的分析在后台跑，跑完自己刷新/提示
    afterCreateGoList();
    toast(`✅ 任务 ${res.content_id} 已创建`
      + (res.image_errors && res.image_errors.length ? `（${res.image_errors.length} 张图未收）` : ""));
    if (res.image_errors && res.image_errors.length) {
      setTimeout(() => toast("部分图片未收：" + res.image_errors.slice(0, 2).join("；")), 2200);
    }
    if (!res.analyze_job_id) { bgSettle(res.task_id, "", seqShared); return; }

    const done = await watchAnalyze(res.analyze_job_id);
    if (done.status === "done") {
      bgSettle(res.task_id, analyzeDoneText(done), seqShared);
    } else if (seqShared === NAV_SEQ) {           // 没走开才弹错误，别打断他在看别的
      alert(`分析没做完：${done.message || "未知原因"}\n任务已建好（${res.content_id}），图片与原文都在；`
        + `可在任务详情页点「🧠 内容分析创作」重跑。`);
    }
  };

  // 录音来源：便签链接 ↔ 飞书妙记
  let intakeSource = "note";
  const srcNoteBtn = q("#ik-src-note");
  const srcFeishuBtn = q("#ik-src-feishu");
  const feishuBox = q("#ik-feishu-box");
  const noteBox = q("#ik-note-box");
  const feishuHint = q("#ik-feishu-hint");
  const feishuSelect = q("#ik-feishu-select");
  let feishuLoaded = false;

  const setSource = (kind) => {
    intakeSource = kind;
    if (srcNoteBtn) srcNoteBtn.classList.toggle("primary", kind === "note");
    if (srcFeishuBtn) srcFeishuBtn.classList.toggle("primary", kind === "feishu");
    if (feishuBox) feishuBox.classList.toggle("hidden", kind !== "feishu");
    if (noteBox) noteBox.classList.toggle("hidden", kind === "feishu");
    if (kind === "feishu" && !feishuLoaded) loadFeishuMinutes();
  };

  function drawFeishuMinutes(items, note) {
    if (!feishuSelect || !feishuHint) return;
    if (!items.length) {
      feishuHint.className = "intake-hint bad";
      feishuHint.textContent = note || "你的飞书妙记里还没有录音（先在飞书里录一段，或在妙记里上传音视频）。";
      feishuSelect.innerHTML = `<option value="">（没有录音）</option>`;
      return;
    }
    feishuHint.className = "intake-hint";
    const at = new Date(feishuMinutesCache.at);
    const cachedAt = `${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
    feishuHint.textContent = `读到 ${items.length} 条录音（最新的在前；进页面时拉的这份，${cachedAt} · 点「🔄 刷新」立即重读）`;
    const keep = feishuSelect.value;
    feishuSelect.innerHTML = items.map(it => {
      const dur = it.duration_sec ? ` · ${Math.floor(it.duration_sec / 60)}分${it.duration_sec % 60}秒` : "";
      const when = (it.started_at || "").slice(0, 16);
      return `<option value="${esc(it.token)}" data-title="${esc(it.title)}">${esc(it.title)}${when ? ` · ${esc(when)}` : ""}${dur}</option>`;
    }).join("");
    // 尽量保留刚才选中的那条，选不到才退到第一条
    if (keep && items.some(it => it.token === keep)) feishuSelect.value = keep;
  }

  async function loadFeishuMinutes(opts) {
    if (!feishuSelect || !feishuHint) return;
    feishuLoaded = true;
    const force = !!(opts && opts.force);
    if (!force && feishuMinutesCache.at) {          // 进页面已经拉过了：直接用
      if (feishuMinutesCache.error) {
        feishuHint.className = "intake-hint bad";
        feishuHint.textContent = feishuMinutesCache.error + "（点「🔄 刷新」重试，或刷新页面）";
        feishuSelect.innerHTML = `<option value="">（读不到录音）</option>`;
      } else {
        drawFeishuMinutes(feishuMinutesCache.items);
      }
      return;
    }
    feishuHint.className = "intake-hint";
    feishuHint.textContent = "正在读取你的飞书妙记…";
    if (!feishuSelect.options.length || force) feishuSelect.innerHTML = `<option value="">读取中…</option>`;
    if (force) feishuMinutesCache = { at: 0, items: [], error: "", loading: false };
    const c = await ensureFeishuMinutes();
    if (c.error) {
      feishuHint.className = "intake-hint bad";
      feishuHint.textContent = c.error + "（点「🔄 刷新」重试）";
      feishuSelect.innerHTML = `<option value="">（读不到录音）</option>`;
      return;
    }
    drawFeishuMinutes(c.items);
  }
  if (srcNoteBtn) srcNoteBtn.onclick = () => setSource("note");
  if (srcFeishuBtn) srcFeishuBtn.onclick = () => setSource("feishu");
  const feishuReload = q("#ik-feishu-reload");
  if (feishuReload) feishuReload.onclick = () => loadFeishuMinutes({ force: true });
  setSource("note");

  // 便签链接：输入/粘贴时就告诉用户识别到几条（回车分隔）
  const noteEl = q("#ik-note");
  const deferEl = q("#ik-defer");
  let deferTouched = false;                       // 用户自己动过开关就不再自动替他改
  function updateNoteHint() {
    const hint = q("#ik-note-hint");
    if (!hint) return;
    const urls = parseNoteUrls(noteEl.value);
    if (!deferTouched && deferEl) deferEl.checked = urls.length >= 2;   // 多条默认「先只建任务」
    if (!urls.length) { hint.textContent = ""; return; }
    const typed = String(noteEl.value || "").replace(/[\r\n,，;；、\s]+/g, " ").trim();
    const leftover = typed && urls.length ? typed.replace(/https?:\/\/\S+/gi, "").trim() : "";
    const defer = deferEl ? deferEl.checked : false;
    hint.innerHTML = urls.length === 1
      ? `识别到 <b>1</b> 条链接${defer ? " · 只建任务，不开始转写" : ""}`
      : `识别到 <b>${urls.length}</b> 条链接（会建 ${urls.length} 个任务`
        + (defer ? `，<b>先不转写</b>：绑好酒款再逐条开始）` : `，最多 3 条同时跑）`)
      + (leftover ? ` <span class="bad">· 其余说明文字已忽略</span>` : "");
  }
  // 多条链接时文本框跟着长高（最多 240px，超过就内部滚动）
  function autoGrowNote() {
    noteEl.style.height = "auto";
    noteEl.style.height = Math.min(noteEl.scrollHeight, 240) + "px";
  }
  window.updateNoteHint = () => { updateNoteHint(); autoGrowNote(); };
  noteEl.addEventListener("input", window.updateNoteHint);
  noteEl.addEventListener("keydown", (event) => {
    // 回车就是「再加一条」，不要在回车时提交表单
    if (event.key === "Enter" && !event.metaKey && !event.ctrlKey) event.stopPropagation();
  });
  if (deferEl) deferEl.addEventListener("change", () => { deferTouched = true; updateNoteHint(); });
  window.updateNoteHint();

  setTimeout(() => (noteEl.value.trim() ? q("#ik-copy").focus() : noteEl.focus()), 30);
}

// 内容分析创作：**唯一的启动实现**。详情页、任务列表卡片、语音转写末尾都走它。
// opts: force（覆盖已有候选）/ research（先做风味调研，默认开）/ setStatus(text, isErr) / onTick
async function startContentAnalyze(tid, opts) {
  const o = opts || {};
  const setSt = o.setStatus || (() => {});
  setSt("已提交，正在读原文 → 写六段候选 → 填封面物料…  0s");
  let jobId;
  try {
    const res = await api(`/api/tasks/${tid}/analyze`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force: !!o.force, research: o.research === false ? 0 : 1 }),
    });
    jobId = res.job_id;
  } catch (e) {
    setSt("触发失败：" + (e.message || e), true);
    return { ok: false, message: e.message || String(e) };
  }
  const seq0 = NAV_SEQ;
  const done = await watchAnalyze(jobId, (s, secs) => {
    setSt(`${s.stage || "分析创作中…"}  ${secs}s`);
    if (o.onTick) o.onTick(s, secs);
  });
  if (done.status === "done") {
    setSt(analyzeDoneText(done));
    bgSettle(tid, analyzeDoneText(done), seq0);
    return { ok: true, done };
  }
  const msg = (done.message || "未知") + (done.raw ? "\n原始输出片段：\n" + String(done.raw).slice(0, 400) : "");
  setSt("出错：" + msg, true);
  return { ok: false, message: msg };
}

// 详情页：拿原文重跑内容分析创作（已有候选时先确认，避免误覆盖）
function wireAnalyze(tid, hasSections) {
  const btn = app.querySelector("#run-analyze");
  const st = app.querySelector("#analyze-status");
  if (!btn) return;
  btn.onclick = async () => {
    if (btn.dataset.busy === "1") return;
    let force = false;
    if (hasSections) {
      force = confirm("该任务已有分段候选。\n\n「确定」= 删掉现有候选并按原文重新分析（现有候选会被替换）\n「取消」= 不重做");
      if (!force) return;
    }
    btn.dataset.busy = "1"; btn.disabled = true;
    const wantResearch = !!(app.querySelector("#an-research") || {}).checked;
    await startContentAnalyze(tid, {
      force, research: wantResearch,
      setStatus: (t, err) => {
        st.className = "sem-status" + (err ? " error" : "");
        st.textContent = t || "";
      },
    });
    btn.disabled = false; btn.dataset.busy = "0";
  };
}

function analyzeBlockHTML(hasSections) {
  return `<div class="analyze-block">
    <button id="run-analyze" class="btn" data-has="${hasSections ? 1 : 0}">🧠 内容分析创作${hasSections ? "（重做）" : ""}</button>
    <label class="intake-auto"><input type="checkbox" id="an-research" checked>
      先做风味调研（默认开）：Whiskybase 事实与评论（读本地抓取产物）+ 小红书检索（调研小号，最多 5 条），约 1–2 分钟；
      调研稿会存成「支撑资料 · 风味调研」，参数行以它为准</label>
    <span class="review-note">拿<em>原始品饮文案</em>重新做一遍分段候选与封面物料。
      ${hasSections ? "已有候选：点开会先确认，确认后旧候选会被替换。" : "约 1–3 分钟。"}</span>
    <div id="analyze-status" class="sem-status"></div>
  </div>`;
}

// 每个任务的视图状态：勾选 / 选中封面 / 当前 tab —— 重渲染与切 tab 后都保留
let lastChecked = {};
// 文案风格「最推荐」路径下的默认勾选（有标注的推荐，不是瞎勾第一条）。
// 规则：title 反差→悬念；story 最短合格；distillery 不勾；params 唯一；flavor 简版；summary 定性→分边。
function _candHay(c) { return `${c.title || ""} ${c.body || ""}`; }
function pickRecommendedCand(key, cands) {
  if (!cands || !cands.length) return null;
  if (key === "title") {
    const contrast = cands.find(c => /反差/.test(_candHay(c)));
    if (contrast) return contrast;
    // analyze 顺序：1 选择 / 2 反差 / 3 悬念 → 无标签时取第 2 条
    if (cands.length >= 2) return cands[1];
    const suspense = cands.find(c => /悬念/.test(_candHay(c)));
    return suspense || cands[cands.length - 1] || cands[0];
  }
  if (key === "story") {
    // 最短合格：优先有正文的最短一条（身份+反常通常更短）
    const withBody = cands.filter(c => (c.body || "").trim());
    const pool = withBody.length ? withBody : cands;
    return [...pool].sort((a, b) => (a.body || "").length - (b.body || "").length)[0];
  }
  if (key === "distillery") return null;          // 近稿默认不勾酒厂段
  if (key === "params") return cands[0];
  if (key === "flavor") {
    const brief = cands.find(c => /简版/.test(_candHay(c)));
    if (brief) return brief;
    return cands[cands.length - 1] || cands[0];  // 通常简版在后
  }
  if (key === "summary") {
    const ding = cands.find(c => /定性/.test(_candHay(c)));
    if (ding) return ding;
    const fen = cands.find(c => /分边/.test(_candHay(c)));
    if (fen) return fen;
    // 推断：无问句 ≈ 定性；有分流词 ≈ 分边
    const noQ = cands.find(c => !/[？?]/.test(c.body || ""));
    if (noQ) return noQ;
    return cands[cands.length - 1] || cands[0];
  }
  return null;
}
function recommendedCandId(key, cands) {
  const c = pickRecommendedCand(key, cands);
  return c ? c.id : null;
}
function applyRecommendedChecks(secData, checked) {
  (secData || []).forEach(g => {
    const id = recommendedCandId(g.key, g.cands);
    if (id != null) checked.add(id);
  });
}

// 勾选状态：内存 + localStorage 双写。以前只在「用户改过」时才记录，
// 默认勾选不留痕；候选一旦重生成（id 变了）或页面刷新，恢复就落空 → 看着像被重置。
function checkedKey(tid) { return `wcs.checked.${tid}`; }
function loadChecked(tid) {
  if (Array.isArray(lastChecked[tid])) return lastChecked[tid];
  try {
    const raw = localStorage.getItem(checkedKey(tid));
    if (raw) { const arr = JSON.parse(raw); if (Array.isArray(arr)) { lastChecked[tid] = arr; return arr; } }
  } catch (e) { /* 隐私模式等忽略 */ }
  return null;
}
function saveChecked(tid, set) {
  const arr = [...set];
  lastChecked[tid] = arr;
  try { localStorage.setItem(checkedKey(tid), JSON.stringify(arr)); } catch (e) { /* 忽略 */ }
}
let lastState = {};
// 每个任务渲染时登记一个「原地刷新器」：后台任务跑完只换对应区块，不整页重建
// （整页重建会把页面顶回去、丢编辑与展开状态 —— 生图完成后"像换了个页面"就是它造成的）
const TASK_REFRESH = {};
function viewState(tid) {
  if (!lastState[tid]) lastState[tid] = { tab: "", selImage: null, stage: "", seq: -1 };
  return lastState[tid];
}

// 详情页默认聚焦哪个 tab（按任务的推进阶段锁定）：
//   已有成品 → 成品 ｜ 已有六段候选 → 文案创作 ｜ 只有转写 → 语音转写 ｜ 都没有 → 文案创作
// 「进入页面」和「阶段推进了」（比如刚跑完分析、刚保存成品）都会按它重新聚焦，
// 同一阶段里用户自己点的 tab 不会被后台刷新顶回去。
function landTabFor(tid, opts) {
  const st = viewState(tid);
  const stage = opts.saved ? "final" : opts.sections ? "copy" : opts.transcript ? "transcript" : "empty";
  const tab = { final: "final", copy: "copy", transcript: "transcript", empty: "copy" }[stage];
  const fresh = st.seq !== NAV_SEQ;                 // 这一次是新进入详情页
  if (fresh || (st.stage && st.stage !== stage)) st.tab = tab;
  st.seq = NAV_SEQ;
  st.stage = stage;
  return st.tab;
}

document.addEventListener("visibilitychange", () => {
  if (!document.hidden && onListRoute()) { if (window.__homePoll) { clearTimeout(window.__homePoll); window.__homePoll = null; } refreshHomeActivity(); }
});

function route() {
  const h = location.hash || "#/";
  if (/^#\/prompts/.test(h)) return renderPrompts();
  const m = h.match(/^#\/task\/(\d+)/);
  if (m) return renderTask(Number(m[1]));
  return renderHome();
}
window.addEventListener("hashchange", () => { NAV_SEQ += 1; route(); });
window.addEventListener("load", () => {
  route();
  ensureFeishuMinutes();          // 进页面就先把飞书妙记列表拉好，弹窗里直接用
});

// 进页面拉一次飞书妙记列表（已在拉 / 已拉到就不再打接口）
async function ensureFeishuMinutes() {
  if (feishuMinutesCache.loading) return feishuMinutesCache;
  if (feishuMinutesCache.at) return feishuMinutesCache;
  feishuMinutesCache.loading = true;
  try {
    const r = await api("/api/feishu/minutes?limit=20");
    feishuMinutesCache = { at: Date.now(), items: r.items || [], error: r.error || "", loading: false };
  } catch (e) {
    feishuMinutesCache = { at: Date.now(), items: [], error: String(e.message || e), loading: false };
  }
  return feishuMinutesCache;
}

// ------- 后台任务跑完时怎么落地（关键：不许把用户正在看的页面切走）-------
// 用户经常「新建完任务就去看别的任务」，这时后台的转写/整理/出稿/生图/重生成跑完了
// 只应提示一声 + 更新列表徽标，不能把详情页跳过去。
let NAV_SEQ = 0;                                   // 每次路由变化 +1，用来判断「操作期间用户自己走开了」
function routeTaskId() {
  const m = (location.hash || "").match(/^#\/task\/(\d+)/);
  return m ? Number(m[1]) : null;
}
// 轮询/后台任务只在自己这条任务还在前台时才动 DOM；否则只更新内存状态，
// 等用户切回这条任务时由 renderTask 从状态重建。不加这个守卫就会「串任务」：
// A 的生图/场景任务跑完时，把占位符和状态写进了 B 的页面。
function scForeground(tid) {
  return Number(routeTaskId()) === Number(tid);
}

function bgSettle(tid, okMsg, sinceSeq) {
  const userMoved = sinceSeq !== undefined && sinceSeq !== NAV_SEQ;
  if (!userMoved && routeTaskId() === tid) {       // 还看着这条任务 → 原地刷新
    if (okMsg) toast(okMsg);
    const pane = (app.querySelector(".tab-pane.active") || {}).dataset;
    const refresh = (TASK_REFRESH[tid] || {})[pane ? pane.pane : ""];
    if (refresh && refresh() !== false) return false;   // ★ 只换那一块，不重建整页
    renderTask(tid, true);                              // 兜底：拿不到刷新器时才整页重建
    return false;
  }
  if (okMsg) toast(okMsg + "（在任务列表点开这条即可查看）");
  refreshHomeActivity();                           // 只在列表页时才会真的刷新
  return true;                                     // 页面没被切走
}

// ------- HOME: one saved version per task -------
let homeTab = "draft";                       // 任务列表 tab：draft（待发布）| published（已发布）

// 「进行中」徽标：转写 / 调研 / 分析创作 / 生图 / 审稿
function activityBadge(a) {
  if (!a) return "";
  const stage = a.stage ? ` · ${esc(a.stage)}` : "";
  return `<span class="activity-badge" title="${esc(a.stage || "")}">
    <span class="spinner"></span>${esc(a.label)} ${a.elapsed}s${stage}</span>`;
}

// 列表页常态轮询：任何一条任务开跑/排队/跑完，列表都会自己跟上（不必手动刷新）
function onListRoute() { return !location.hash || location.hash === "#/" || location.hash === "#"; }

function scheduleHomePoll(delay) {
  if (window.__homePoll) return;
  if (!onListRoute()) return;                                  // 不在列表页就不轮询
  window.__homePoll = setTimeout(refreshHomeActivity, delay || 5000);
}

// 只更新「进行中」徽标：同一个任务状态没变就原地换字，变了才整页刷一次（并保留滚动位置）
async function refreshHomeActivity() {
  window.__homePoll = null;
  if (!onListRoute()) return;
  let tasks;
  try { tasks = await api("/api/tasks"); } catch (e) { scheduleHomePoll(10000); return; }
  const byId = {};
  tasks.forEach(t => { byId[t.id] = t; });
  let needFull = false;
  // 任务集合变了（新建/删除）→ 必须整页刷，否则新任务的卡片根本不在页面上
  const renderedIds = new Set([...app.querySelectorAll(".task-block[data-task]")].map(el => +el.dataset.task));
  const incomingIds = new Set(tasks.map(t => t.id));
  if (renderedIds.size !== incomingIds.size || [...incomingIds].some(id => !renderedIds.has(id))) needFull = true;

  app.querySelectorAll(".act-slot[data-act]").forEach(slot => {
    const t = byId[slot.dataset.act];
    if (!t) { needFull = true; return; }                       // 任务被删了 → 整页刷
    const had = slot.dataset.had === "1", has = !!t.activity;
    if (had !== has) { needFull = true; return; }              // 开跑/跑完 → 整页刷一次看新结果
    if (has) slot.innerHTML = activityBadge(t.activity);       // 还在跑 → 原地更新秒数/阶段
  });
  if (needFull) { renderHome(true); return; }
  const busy = tasks.some(t => t.activity);
  scheduleHomePoll(busy ? 5000 : 10000);                       // 空闲时降频，省点请求
}

// 便签链接的短码：notes.realme.com/s/xxxx → xxxx（同名酒款就靠这个区分）
function noteTail(url) {
  const s = String(url || "").trim();
  if (!s) return "";
  const m = s.match(/\/s\/([^/?#]+)/);
  return m ? m[1] : s.replace(/^https?:\/\//, "").slice(0, 18);
}

function intakeChip(t) {
  const state = t.intake_state || "done";
  const map = {
    pending: `<span class="intake-chip pending" title="已建任务但还没转写：先绑酒款，再点「▶ 开始转写」">待转写</span>`,
    running: `<span class="intake-chip running" title="正在转写这条便签">转写中</span>`,
    interrupted: `<span class="intake-chip warn" title="上次转写被打断，可以「▶ 开始转写」接着跑">转写中断</span>`,
    failed: `<span class="intake-chip bad" title="上次转写失败，可以重试">转写失败</span>`,
  };
  return map[state] || "";
}

function taskBlockHTML(t) {
  const published = t.status === "published";
  const day = (t.published_at || "").slice(5, 10).replace("-", "/");
  const finTitle = ((t.saved && t.saved.copy && t.saved.copy.title) || "").trim();   // 成品＝当前正式版本
  const state = t.intake_state || "done";
  const canStart = state === "pending" || state === "interrupted" || state === "failed";
  // 便签链接 / 录音时长以前在 meta 行展示，现在列表不展示（详情页可见），这里不再取
  const dup = (t.name_dup || 0) > 1
    ? `<span class="intake-chip dup" title="有 ${t.name_dup} 个任务用了同一个酒名；看便签短码区分，别当成重复数据">同名 ${t.name_dup} 条</span>`
    : "";
  // 酒标图：认「这条链接是哪支酒」最直接的证据；还没取到的给个补取按钮
  const thumb = t.bottle_thumb
    ? `<img class="task-thumb" src="${esc(t.bottle_thumb)}" alt="酒标图" title="这条链接里的酒标图"
        onclick="event.stopPropagation();openLightbox('${esc(t.bottle_thumb)}','酒标图','')">`
    : (canStart ? `<button class="task-thumb empty" data-prefetch="${t.id}"
        title="这条链接还没取到酒标图，点一下重新取（只取料，不转写）">🖼<span>取图</span></button>` : "");

  return `
    <section class="task-block" data-task="${t.id}">
      <div class="task-head">
        ${thumb ? `<div class="task-thumb-box">${thumb}</div>` : ""}
        <div>
          <div class="task-name">${esc(t.name)}
            <span class="act-slot" data-act="${t.id}" data-had="${t.activity ? 1 : 0}">${activityBadge(t.activity)}</span>
            ${intakeChip(t)}
            ${dup}
            <span class="task-open-hint">打开详情 →</span>
            ${published ? `<span class="pub-badge">已发布${day ? " · " + esc(day) : ""}</span>` : ""}
            ${(!published && t.scheduled_at) ? `<span class="sched-badge">⏰ ${esc(t.scheduled_at.slice(5))}</span>` : ""}
          </div>
          ${finTitle ? `<div class="task-final-title" title="成品：这条任务当前正式版本的标题（发布时用的就是它）">
            <span class="tag">成品标题</span>${esc(finTitle)}</div>` : ""}
          ${"" /* 列表里不再展示 meta 行（CID / 便签短码 / 酒厂 / 工作区图数 / 关联商品）：这些进详情页看，列表只留酒款名 + 成品标题 + 操作 */}
        </div>
        <div class="task-actions">
          ${t.brief && t.brief.complete ? "" : `<div class="task-counts"><span class="warn-badge">物料未齐</span></div>`}
          ${t.has_source ? `<button class="btn mini" data-analyze="${t.id}" data-has="${t.has_candidates ? 1 : 0}"
            title="${t.has_candidates ? "已有分段候选：点会先确认，确认后按原文重做六段候选 + 封面物料" : "拿原文做内容分析创作：六段候选文案 + 封面物料，约 1–3 分钟"}">🧠 内容分析创作${t.has_candidates ? "（重做）" : ""}</button>` : ""}
          ${canStart ? `<button class="btn mini" data-bind="${t.id}"
            title="绑定商品库酒款：参数以商品库为准，转写纠错也拿它当参考">🎯 绑定酒款</button>
          <button class="btn mini pub" data-start="${t.id}" data-cid="${esc(t.content_id || "")}"
            title="按这条任务的便签链接开始转写">▶ 开始转写</button>` : ""}
          <button class="btn mini ${published ? "" : "pub"}" data-pub="${t.id}" data-next="${published ? "draft" : "published"}"
            title="${published ? "退回待发布" : "标记这款已发布到平台"}">${published ? "↩ 撤回" : "✅ 标记已发布"}</button>
          <button class="btn mini danger" data-del="${t.id}" title="删除这个任务（连同文案、图片与工作区）">🗑 删除</button>
        </div>
      </div>
      ${finalsStripHTML(t)}
      <div class="cards-grid">
        ${t.saved ? comboCard(t.saved, t.id)
          : (canStart ? `<div class="no-cards">还没转写：看左边酒标图认酒款 →「🎯 绑定酒款」→「▶ 开始转写」。
              <a href="#/task/${t.id}">打开这条任务 →</a></div>`
                      : `<div class="no-cards">尚未保存版本。<a href="#/task/${t.id}">去搭配并保存 →</a></div>`)}
      </div>
    </section>`;
}

// 任务列表每行：终版封面图（一行最多 10 张）
function finalsStripHTML(t) {
  const list = t.finals || [];
  if (!list.length) return "";
  const total = t.final_count || list.length;
  const more = total > list.length ? `（共 ${total} 张，显示最新 ${list.length} 张）` : "";
  return `<div class="finals-strip">
    <div class="finals-head">✅ 终版封面 <b>${total}</b> 张${more}</div>
    <div class="finals-grid">
      ${list.map(f => `<img src="${esc(f.image_url)}" alt="${esc(f.note || "")}" title="${esc(f.note || "")}"
          onclick="event.stopPropagation();openLightbox('${esc(f.image_url)}','${esc(f.note || "")}','')">`).join("")}
    </div>
  </div>`;
}

// 列表页给「待转写」的任务绑酒款：搜商品库 → 一点就绑（与详情页同一个接口）
function openProductPicker(tid, onDone) {
  const m = document.getElementById("modal");
  m.innerHTML = `<div class="lightbox-backdrop" onclick="closeLightbox()"></div>
    <div class="lightbox" onclick="event.stopPropagation()">
      <button class="lightbox-close" onclick="closeLightbox()">✕</button>
      <div class="lightbox-head">🎯 绑定酒款 · 商品库商品</div>
      <div class="intake-body">
        <label class="edit-label">搜商品库<span class="opt">酒款名 / 酒厂 / 商品编码 / WB 号；绑定后任务参数以商品库为准</span></label>
        <div class="prod-search">
          <input class="edit-title-input" id="pk-q" placeholder="例：Laphroaig 12 / 235 / 281640">
          <button class="btn" id="pk-find">🔍 搜索</button>
        </div>
        <div class="intake-hint" id="pk-status"></div>
        <div id="pk-results"></div>
        ${tid ? `<div class="edit-actions"><button class="btn" id="pk-unlink">解除关联</button></div>` : ""}
      </div>
    </div>`;
  m.classList.remove("hidden");
  document.addEventListener("keydown", lightboxEsc);
  const q2 = s => m.querySelector(s);
  const setSt = (t, err) => {
    const el = q2("#pk-status");
    if (el) { el.className = "intake-hint" + (err ? " bad" : ""); el.textContent = t || ""; }
  };
  const search = async () => {
    setSt("搜索中…");
    let r;
    try { r = await api(`/api/products?q=${encodeURIComponent(((q2("#pk-q") || {}).value || "").trim())}`); }
    catch (e) { setSt("搜索失败：" + (e.message || e), true); return; }
    const box = q2("#pk-results");
    if (!box) return;
    if (!r.items || !r.items.length) { box.innerHTML = `<div class="no-cards">没搜到商品（换个关键词，或用商品编码 / WB 号）</div>`; setSt(""); return; }
    box.innerHTML = r.items.map(prodRowHTML).join("");
    setSt(`找到 ${r.items.length} 条，点「关联」绑到这条任务上`);
    box.querySelectorAll("[data-link]").forEach(b => b.onclick = async () => {
      b.disabled = true; b.textContent = "关联中…";
      try {
        const res = await api(`/api/tasks/${tid}/product`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ product_id: +b.dataset.link }),
        });
        closeLightbox();
        toast(`✅ 已绑定「${res.product.name}」`);
        if (onDone) onDone();
      } catch (e) { setSt("关联失败：" + (e.message || e), true); b.disabled = false; b.textContent = "关联"; }
    });
  };
  q2("#pk-find").onclick = search;
  q2("#pk-q").onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); search(); } };
  if (q2("#pk-unlink")) q2("#pk-unlink").onclick = async () => {
    if (!confirm("解除与商品库商品的关联？（任务上的酒厂/WB 号不会被清掉）")) return;
    try { await api(`/api/tasks/${tid}/product`, { method: "DELETE" }); closeLightbox(); toast("已解除关联"); if (onDone) onDone(); }
    catch (e) { setSt("解除失败：" + (e.message || e), true); }
  };
  search();                                        // 打开就按默认关键词先搜一遍
  setTimeout(() => { const el = q2("#pk-q"); if (el) el.focus(); }, 30);
}

// 按便签链接开转（批量导入建好的「待转写」空壳，绑好酒款后点这里）
async function startIntakeFor(tid, opts) {
  const options = opts || {};
  let r;
  try {
    r = await api(`/api/tasks/${tid}/resume-intake`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({}),
    });
  } catch (e) {
    if (!options.quiet) alert("开始转写失败：" + (e.message || e));
    return { ok: false, message: (e.message || String(e)) };
  }
  const seq = NAV_SEQ;
  const done = await watchNoteIntake(r.job_id, (st, secs) => {
    if (options.onTick) options.onTick(st, secs);
  });
  if (done.status === "done") {
    bgSettle(tid, `✅ ${done.content_id || r.content_id || ""} 转写完成（${done.chars || 0} 字）`, seq);
    return { ok: true, done };
  }
  const msg = done.message || "未知原因";
  if (!options.quiet) alert(`转写没成功：${msg}\n（这条任务还在列表里，可以再点「▶ 开始转写」重试）`);
  return { ok: false, message: msg };
}

async function renderHome(keepScroll) {
  const keepY = keepScroll ? window.scrollY : 0;
  let tasks;
  try { tasks = await api("/api/tasks"); } catch (e) { app.innerHTML = `<div class="err">加载失败: ${esc(e.message)}</div>`; return; }
  const drafts = tasks.filter(t => t.status !== "published");
  const published = tasks.filter(t => t.status === "published");
  const shown = homeTab === "published" ? published : drafts;
  const pending = tasks.filter(t => t.intake_state === "pending");
  const head = `<div class="home-head">
      <div>
        <h1 class="page-title">任务列表</h1>
        <p class="home-hint">上传酒款的<em>品饮文案 + 图片</em> → 自动建任务（唯一内容ID + 工作区）并做内容分析创作：六段候选文案 + 封面物料。</p>
      </div>
      <div class="home-head-actions">
        ${pending.length ? `<button class="btn big" id="start-pending"
          title="把所有「待转写」任务按各自的便签链接开始转写（最多 3 条同时跑）">▶ 开始转写（待转写 ${pending.length} 条）</button>` : ""}
        <button class="btn primary big" onclick="openIntakeModal()">＋ 新建任务</button>
      </div>
    </div>` +
    (tasks.length ? `<div class="tabbar">
      <button class="tab ${homeTab === "draft" ? "active" : ""}" data-home-tab="draft">📝 待发布 <span class="tab-count">${drafts.length}</span></button>
      <button class="tab ${homeTab === "published" ? "active" : ""}" data-home-tab="published">✅ 已发布 <span class="tab-count">${published.length}</span></button>
    </div>` : "");

  const empty = homeTab === "published"
    ? `<div class="empty">这里还没有已发布的。在「待发布」里点「✅ 标记已发布」，这条就会移过来。</div>`
    : (tasks.length
        ? `<div class="empty">待发布清空了 🎉 全在「已发布」里，需要改的话点那条的「↩ 撤回」。</div>`
        : `<div class="empty">还没有任务。点右上角「＋ 新建任务」，把品饮文案和图片传上来就能开工。</div>`);

  app.innerHTML = head + (shown.length ? shown.map(taskBlockHTML).join("") : empty);
  if (keepScroll) requestAnimationFrame(() => window.scrollTo(0, keepY));   // 自动刷新时别把页面顶回去

  app.querySelectorAll("[data-home-tab]").forEach(btn => {
    btn.onclick = () => { homeTab = btn.dataset.homeTab; renderHome(); };
  });
  // 点卡片任意空白处进详情；按钮、链接、图片、表单、拖选文字都不触发（防冲突）
  app.querySelectorAll(".task-block[data-task]").forEach(block => {
    block.addEventListener("click", (event) => {
      if (event.target.closest("button, a, input, select, textarea, label, img, .task-actions")) return;
      if (event.defaultPrevented) return;
      const sel = window.getSelection ? String(window.getSelection()) : "";
      if (sel.trim()) return;                       // 正在选文字复制，别跳页
      location.hash = `#/task/${block.dataset.task}`;
    });
  });
  // 列表中直接跑内容分析创作（不用进详情）
  app.querySelectorAll("[data-analyze]").forEach(btn => {
    btn.onclick = async (e) => {
      e.stopPropagation();
      const tid = btn.dataset.analyze;
      const has = btn.dataset.has === "1";
      if (has && !confirm("该任务已有分段候选。\n\n「确定」= 删掉现有候选并按原文重新分析（现有候选会被替换）\n「取消」= 不重做")) return;
      const old = btn.textContent;
      btn.disabled = true;
      btn.textContent = "分析中 0s";
      const r = await startContentAnalyze(tid, {
        force: has,
        onTick: (st, secs) => { btn.textContent = `分析中 ${secs}s`; },
      });
      btn.disabled = false;
      btn.textContent = old;
      if (onListRoute()) renderHome(true);          // 已经切到详情页就别重绘列表把他顶走
    };
  });
  // 待转写：补取酒标图 / 绑定酒款 / 开始转写（批量导入后的三步）
  app.querySelectorAll("[data-prefetch]").forEach(btn => {
    btn.onclick = async (e) => {
      e.stopPropagation();
      btn.disabled = true;
      btn.innerHTML = `<span>取图中…</span>`;
      let jobId;
      try {
        const r = await api("/api/intake/prefetch", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ task_id: +btn.dataset.prefetch }),
        });
        jobId = r.job_id;
      } catch (err) {
        toast("取图失败：" + (err.message || err));
        btn.disabled = false; btn.innerHTML = "🖼<span>取图</span>";
        return;
      }
      const done = await watchPrefetch(jobId, (st) => { btn.innerHTML = `<span>${esc(st.stage || "取图中")}</span>`; });
      if (done.status === "done") toast(`🖼 取到 ${done.images || 0} 张酒标图`);
      else toast("取图失败：" + (done.message || "未知原因"));
      if (onListRoute()) renderHome(true);
    };
  });
  app.querySelectorAll("[data-bind]").forEach(btn => {
    btn.onclick = (e) => {
      e.stopPropagation();
      openProductPicker(btn.dataset.bind, () => { if (onListRoute()) renderHome(true); });
    };
  });
  app.querySelectorAll("[data-start]").forEach(btn => {
    btn.onclick = async (e) => {
      e.stopPropagation();
      const tid = btn.dataset.start;
      const old = btn.textContent;
      btn.disabled = true;
      btn.textContent = "转写中 0s";
      const r = await startIntakeFor(tid, { onTick: (st, secs) => { btn.textContent = `转写中 ${secs}s`; } });
      if (!r.ok) { btn.disabled = false; btn.textContent = old; }
      if (onListRoute()) renderHome(true);
    };
  });
  const startPending = app.querySelector("#start-pending");
  if (startPending) startPending.onclick = async () => {
    const list = pending.slice();
    if (!list.length) return;
    const unbound = list.filter(t => !t.product_id).length;
    if (!confirm(`把 ${list.length} 条「待转写」任务都开始转写？\n\n`
      + (unbound ? `其中 ${unbound} 条还没绑定酒款（转写完也能再绑）。\n\n` : "")
      + `最多 3 条同时跑，每条录音通常 1–3 分钟。`)) return;
    startPending.disabled = true;
    const queue = list.slice();
    const total = queue.length;
    let ok = 0, bad = 0;
    const draw = () => { startPending.textContent = `转写中… ${ok + bad}/${total}`; };
    draw();
    await Promise.all(Array.from({ length: Math.min(3, queue.length) }, async () => {
      while (queue.length) {
        const t = queue.shift();
        const r = await startIntakeFor(t.id, { quiet: true });
        if (r.ok) ok++; else bad++;
        draw();
      }
    }));
    toast(`✅ ${ok}/${total} 条转写完成${bad ? `，${bad} 条失败（可单条重试）` : ""}`);
    if (onListRoute()) renderHome(true);
  };
  // 常态轮询徽标（原地改文字，不重建 DOM —— 重建会让页面跳、丢滚动位置）
  scheduleHomePoll(5000);
  app.querySelectorAll("[data-del]").forEach(btn => {
    btn.onclick = async (e) => {
      e.stopPropagation();
      const tid = btn.dataset.del;
      const block = btn.closest(".task-block");
      const raw = (block && block.querySelector(".task-name")) ? block.querySelector(".task-name").textContent : "";
      const nm = raw.replace(/\s+/g, " ").trim().slice(0, 40);
      if (!confirm(`删除任务「${nm}」？\n\n会连同它的所有正文、图片和整个工作区目录一起删掉，不能撤销。`)) return;
      btn.disabled = true; btn.textContent = "删除中…";
      try {
        const r = await api(`/api/tasks/${tid}`, { method: "DELETE" });
        toast(`🗑 已删除 ${r.deleted.content_id}（正文 ${r.deleted.copies} 条 · 图 ${r.deleted.images} 张 · 工作区已清）`);
        if ((location.hash || "").includes(`/task/${tid}`)) location.hash = "#/";
        renderHome();
      } catch (err) {
        alert("删除失败：" + (err.message || err));
        btn.disabled = false; btn.textContent = "🗑 删除";
      }
    };
  });
  app.querySelectorAll("[data-pub]").forEach(btn => {
    btn.onclick = async (e) => {
      e.stopPropagation();
      const next = btn.dataset.next;
      btn.disabled = true;
      try {
        const r = await api(`/api/tasks/${btn.dataset.pub}/publish`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ status: next }),
        });
        toast(r.status === "published" ? "✅ 已标记为已发布（已移到「已发布」tab）" : "↩ 已退回「待发布」tab");
        renderHome();
      } catch (err) { alert("流转失败：" + (err.message || err)); btn.disabled = false; }
    };
  });
}

function comboCard(saved, taskId) {
  if (!saved || !saved.copy || !saved.image) return "";
  const c = saved;
  return `<article class="card row-card" onclick="location.hash='#/task/${taskId}'">
    <div class="card-img"><img src="${esc(c.image.image_url)}" alt=""></div>
    <div class="card-body">
      <div class="card-text scroll">${esc(c.copy.body || "")}</div>
      <div class="card-actions">
        <button class="btn mini" onclick="event.stopPropagation();copyTextFromEl(this)" data-title="${esc(c.copy.title)}" data-body="${esc(c.copy.body)}">📋 文案</button>
        <button class="btn mini" onclick="event.stopPropagation();copyImageFromEl(this)" data-url="${esc(c.image.image_url)}">🖼 图片</button>
      </div>
    </div>
  </article>`;
}

// ------- Tab 骨架 -------
function tabbarHTML(state, copyCount, coverCount, briefStatus, hasFinal, hasTranscript, tidyRunning) {
  const dot = briefStatus && briefStatus.complete ? "" : ' <span class="tab-warn">!</span>';
  const trTab = hasTranscript
    ? `<button class="tab ${state.tab === "transcript" ? "active" : ""}" data-tab="transcript">🎙 语音转写 ${tidyRunning ? '<span class="tab-count warn">整理中</span>' : '<span class="tab-count">审核</span>'}</button>`
    : "";
  return `<div class="tabbar">
    ${trTab}
    <button class="tab ${state.tab === "copy" ? "active" : ""}" data-tab="copy">📝 文案创作 <span class="tab-count">${copyCount}</span></button>
    <button class="tab ${state.tab === "scene" ? "active" : ""}" data-tab="scene">🎬 封面创作 <span class="tab-count">${coverCount}</span>${dot}</button>
    <button class="tab ${state.tab === "final" ? "active" : ""}" data-tab="final">📦 成品 ${hasFinal ? '<span class="tab-count ok">已保存</span>' : '<span class="tab-count warn">未保存</span>'}</button>
  </div>`;
}

// ------- 成品 tab：最终确定的标题 / 文案 / 封面 -------
function baseNameOf(p) {
  return String(p || "").split(/[/\\]/).pop() || "";
}

// 把正文拆成「正文 + 尾部标签」。≥2 个连续标签、或末行就是一个标签，都算标签行；
// 正文里的单个 #13（桶号）不会被误当标签。
function splitTags(body) {
  const s = String(body || "").replace(/\r\n?/g, "\n");
  const m = s.match(/[\s\u3000]*(?:(?:#[^\s#]+)[\s\u3000]*){2,}$/);
  if (m) return { text: s.slice(0, m.index).trim(), tags: m[0].match(/#[^\s#]+/g) || [] };
  const lines = s.split("\n");
  const last = (lines[lines.length - 1] || "").trim();
  if (/^#[^\s#]+$/.test(last)) return { text: lines.slice(0, -1).join("\n").trim(), tags: [last] };
  return { text: s.trim(), tags: [] };
}
function joinTags(text, tags) {
  const t = String(text || "").trim();
  const list = (tags || []).filter(Boolean);
  if (!list.length) return t;
  return (t ? t + "\n\n" : "") + list.join(" ");
}
function normalizeTagInput(v) {
  const s = String(v || "").trim().replace(/^#+/, "").replace(/[\s\u3000#]+/g, "");
  return s ? "#" + s : "";
}

// 标签行交互：点＋添加 / 点标签改字 / 悬停 ✕ 删除。改完直接 PUT 当前定稿（原地更新，不归档）
function wireFinaleTags(tid, saved) {
  const pullBtn = document.getElementById("pull-tags");
  if (pullBtn) pullBtn.onclick = async () => {
    pullBtn.disabled = true;
    const label = pullBtn.textContent;
    pullBtn.textContent = "拉取中…";
    try {
      const r = await api(`/api/tasks/${tid}/tags/pull`, { method: "POST" });
      toast(r.added && r.added.length
        ? `🏷 已补 ${r.added.length} 个：#${r.added.join(" #")}（共 ${r.tags.length} 个）`
        : `🏷 标签已是最全（${r.tags.length} 个），没有需要补的`);
      renderTask(tid);
    } catch (e) {
      alert("拉取标签失败：" + (e.message || e));
      pullBtn.disabled = false;
      pullBtn.textContent = label;
    }
  };

  const wrap = document.querySelector(".finale-tags");
  if (!wrap || !saved || !saved.copy) return;
  const mid = saved.copy.id;
  const { text, tags } = splitTags(saved.copy.body || "");

  const commit = async (list) => {
    try {
      await api(`/api/materials/${mid}`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ body: joinTags(text, list) }),
      });
      toast("✅ 标签已更新");
      renderTask(tid);
    } catch (e) { alert("保存失败：" + (e.message || e)); }
  };

  // 把一个 chip 换成输入框；onDone(值) —— 传 null 表示取消
  const toInput = (node, initial, onDone) => {
    const inp = document.createElement("input");
    inp.className = "tag-edit";
    inp.value = initial || "#";
    inp.size = Math.max(5, inp.value.length + 1);
    node.replaceWith(inp);
    inp.focus();
    inp.setSelectionRange(inp.value.length, inp.value.length);
    let done = false;
    const finish = (save) => {
      if (done) return;
      done = true;
      onDone(save ? normalizeTagInput(inp.value) : null);
    };
    inp.addEventListener("keydown", ev => {
      if (ev.key === "Enter") { ev.preventDefault(); finish(true); }
      else if (ev.key === "Escape") { ev.preventDefault(); finish(false); }
    });
    inp.addEventListener("blur", () => finish(true));
  };

  const addBtn = wrap.querySelector(".tagadd");
  if (addBtn) addBtn.onclick = () => {
    const ph = document.createElement("span");
    addBtn.replaceWith(ph);
    toInput(ph, "#", (val) => {
      if (val && !tags.includes(val)) commit([...tags, val]);
      else renderTask(tid);
    });
  };

  wrap.querySelectorAll(".tagchip").forEach(chip => {
    const cur = chip.dataset.tag || "";
    const del = chip.querySelector(".tagdel");
    if (del) del.onclick = (e) => { e.stopPropagation(); commit(tags.filter(t => t !== cur)); };
    chip.onclick = () => {
      toInput(chip, cur, (val) => {
        if (val === null) { renderTask(tid); return; }              // Esc：原样恢复
        if (!val) { commit(tags.filter(t => t !== cur)); return; }  // 清空 = 删除
        if (val === cur) { renderTask(tid); return; }
        const next = tags.map(t => (t === cur ? val : t)).filter((t, i, a) => a.indexOf(t) === i);
        commit(next);
      });
    };
  });
}

// 成品「真实性校验」的状态标签：未校验 / 已校验 / 待确认
function finalCheckState(finalCheck) {
  const fc = finalCheck || {};
  const state = fc.state || "unverified";
  const doubts = fc.doubts || [];
  if (state === "verified") return { key: "verified", label: "✅ 已校验", cls: "ok", doubts };
  if (state === "doubts") return { key: "doubts", label: `⚠️ 待确认${doubts.length ? `（${doubts.length} 个疑问点）` : ""}`, cls: "warn", doubts };
  return { key: "unverified", label: fc.stale ? "⚪ 未校验（文案已改）" : "⚪ 未校验", cls: "none", doubts };
}

function finalVerifyHTML(task, finalCheck) {
  const fc = finalCheck || {};
  const st = finalCheckState(fc);
  const checks = fc.checks || [];
  const doubts = fc.doubts || [];
  const when = (fc.at || "").slice(5, 16).replace("T", " ");
  const srcNote = [fc.facts_used ? "商品库参数" : "", fc.research_used ? "风味调研资料" : ""].filter(Boolean).join(" + ") || "仅酒款名";
  const partialNote = fc.partial ? `<span class="fv-warn" title="本地脚本的核对已经出结果；模型复核完会自动补上「为什么存疑 / 去哪核」的细节">模型复核中…（本地核对已完成 ${checks.length + doubts.length} 项）</span>` : "";
  return `<div class="finale-verify" data-verify="${Number(task.id) || 0}">
    <div class="fv-head">
      <span class="fc-badge ${st.cls}">${st.label}</span>
      <button class="btn mini" id="fv-run" title="把文中的年份 / 度数 / 桶型 / 瓶数等说法抽出来，跟商品库参数和调研资料逐条核对；对不上或没依据的会列进「疑问点」">🔍 校验文章真实性</button>
      ${fc.stale ? `<span class="fv-warn">文案改过了，这份校验已失效</span>` : ""}
      ${partialNote}
      ${when ? `<span class="muted fv-when">上次校验 ${esc(when)} · 依据：${esc(srcNote)}</span>` : ""}
      <span class="sem-status" id="fv-status"></span>
    </div>
    ${checks.length ? `<details class="fv-checks" ${doubts.length ? "" : "open"}>
      <summary>✅ 已核对 ${checks.length} 项数据${doubts.length ? "" : "（全部对得上）"}</summary>
      <table>
        <thead><tr><th>字段</th><th>文中说法</th><th>权威值</th><th>依据</th></tr></thead>
        <tbody>${checks.map(c => `<tr><td>${esc(c.field || "")}</td><td>${esc(c.claim || "")}</td><td>${esc(c.expected || "—")}</td><td>${esc(c.evidence || c.source || "")}</td></tr>`).join("")}</tbody>
      </table>
    </details>` : ""}
    ${doubts.length ? `<div class="fv-doubts">
      <div class="fv-doubts-head">⚠️ 疑问点 ${doubts.length} 条 <span class="muted">（这些说法没有对上权威资料，发布前确认一下；核完改文再校验一次，就会变回「已校验」）</span></div>
      <ol>${doubts.map(d => `<li>
        <div class="fv-doubt-claim"><b>${esc(d.field || "数据")}</b>：文中写「${esc(d.claim || "")}」${d.expected ? ` · 权威值「${esc(d.expected)}」` : ""}</div>
        <div class="fv-doubt-why">为什么存疑：${esc(d.why || "没有找到能支撑这条说法的资料")}</div>
        <div class="fv-doubt-how">去哪核：${esc(d.how_to_check || "Whiskybase / 装瓶商官方页 / 商品库")}</div>
      </li>`).join("")}</ol>
    </div>` : (st.key === "verified" ? `<div class="fv-doubts none">没有疑问点 🎉</div>` : "")}
  </div>`;
}

function finaleHTML(task, saved, lockedSource) {
  // 成品里只显示文件名（全路径放在 title 里，复制拿到的仍是完整路径）
  const lockFile = lockedSource && lockedSource.path ? baseNameOf(lockedSource.path) : "";
  const lockRow = lockFile ? `<div class="finale-lock" data-lock-path="${esc(lockedSource.path)}">
    <span class="finale-lock-tag">📌 封面来源</span>
    <code title="${esc(lockedSource.path)}">${esc(lockFile)}</code>
    <button class="btn mini" onclick="copyLockedPath(this)" title="复制文件名（${esc(lockFile)}）；完整路径：${esc(lockedSource.path)}">📋 复制文件名</button>
  </div>` : "";
  if (!saved || !saved.copy) {
    return `<div class="finale-empty">
      <h2>还没有成品</h2>
      <p>成品的来源是任务当前的<b>正式版本</b>：</p>
      <ol>
        <li>到「📝 文案创作」逐段勾选素材 → 点「📌 用勾选内容更新正式版本」</li>
        <li>到「🎬 封面创作」出一张实拍场景封面 → 点「📌 设为正式封面」</li>
      </ol>
      <p class="muted">两者都齐了，这里就会显示最终要发布的标题、文案和封面。</p>
    </div>`;
  }
  const c = saved.copy, img = saved.image;
  const body = c.body || "";
  const chars = body.replace(/\s/g, "").length;
  const { text: bodyNoTags, tags } = splitTags(body);
  const imgVariant = img ? ((img.variant === "draft" || img.variant === "final" || img.variant === "asset") ? img.variant : "draft") : "";
  const coverWarn = !img ? ""
    : (imgVariant === "asset"
      ? `<div class="finale-warn">当前成品配的是一张<b>物料图</b>（${esc(baseNameOf(img.rel_path || img.image_path))}），不是生成封面。去「🎬 封面创作」出一张，再点右侧「📌 设为正式封面」。</div>`
      : (imgVariant === "draft"
        ? `<div class="finale-warn">当前成品配的是<b>草稿版</b>封面。定稿建议换成正式版：去「🎬 封面创作」出一张再点「📌 设为正式封面」。</div>`
        : ""));
  const covers = (task && task.scene_covers) || [];
  const coverRow = covers.length ? `<div class="finale-covers">
    <div class="finale-covers-head">🎬 封面候选 <span class="muted">实拍场景成品记录 ${covers.length} 张 · 点一张就换成它</span></div>
    <div class="finale-covers-grid">
      ${covers.map(item => `<button class="finale-cover-cell ${img && img.id === item.id ? "sel" : ""}"
        data-cover="${item.id}" title="${esc(item.rel_path)}"
        onclick="useSceneCover(${Number(task.id) || 0}, ${item.id}, this)">
        <img src="${esc(item.image_url)}" alt="">
        ${img && img.id === item.id ? '<span class="finale-cover-tag">当前封面</span>' : ""}
      </button>`).join("")}
    </div>
  </div>` : "";
  return `<div class="finale-layout">
    <div class="finale-cover">
      ${img
        ? `<img src="${esc(img.image_url)}" alt="封面" onclick="openLightbox('${esc(img.image_url)}','${esc(img.note || "")}','${esc(img.image_path || "")}')">`
        : `<div class="finale-nocover">还没配封面<br><span>去「🎬 封面创作」出一张并设为正式封面</span></div>`}
      <div class="finale-cover-meta">${img ? esc(baseNameOf(img.rel_path || img.image_path)) : "—"}</div>
      ${coverRow}
    </div>
    <div class="finale-copy">
      <div class="finale-head">
        <span class="cid-badge">${esc(task.content_id || "")}</span>
        <span class="finale-stat">${chars} 字</span>
        <span class="finale-stat">${tags.length} 个标签</span>
        <span class="finale-stat">保存于 ${esc((c.created_at || "").slice(5, 16))}</span>
      </div>
      ${coverWarn}
      ${lockRow}
      <h2 class="finale-title">${esc(c.title || "（无标题）")}<span class="fc-badge ${finalCheckState(task.final_check).cls} fc-badge-inline">${finalCheckState(task.final_check).label}</span></h2>
      <div class="finale-body">${esc(bodyNoTags || body)}</div>
      <div class="finale-tags" data-copy-id="${esc(c.id)}">
        <button class="tagadd" title="添加标签">＋</button>
        ${tags.map(t => `<span class="tagchip" data-tag="${esc(t)}" title="点击改文字">
          <span class="tagtext">${esc(t)}</span><button class="tagdel" title="删除这个标签">✕</button>
        </span>`).join("")}
      </div>
      <div class="finale-tags-hint">标签：点「＋」添加 / 点标签改字 / 悬停出现 ✕ 删除（直接改当前正式版本，不产生新的归档）
        <button class="btn mini" id="pull-tags" title="按 HOUSE-STYLE 规则补齐标签：固定四件套置前 + 从正文与酒款名识别酒厂/桶型/产区词，去重后最多 9 个。已有的标签一个都不会删。">🏷 拉取标签</button>
      </div>
      <div class="finale-actions">
        <button class="btn primary" onclick="copyTextFromEl(this)" data-title="${esc(c.title || "")}" data-body="${esc(body)}">📋 复制标题 + 文案</button>
        <button class="btn" onclick="copyTextFromEl(this)" data-title="" data-body="${esc(bodyNoTags || body)}">📋 只复制正文</button>
        ${img ? `<button class="btn" onclick="copyImageFromEl(this)" data-url="${esc(img.image_url)}">🖼 复制封面</button>` : ""}
        ${img ? `<a class="btn" href="${esc(img.image_url)}" download="${esc(baseNameOf(img.rel_path || img.image_path))}">⬇ 下载封面</a>` : ""}
      </div>
      ${finalVerifyHTML(task, task.final_check)}
      <div id="xhs-publish" class="xhs-pub"><div class="xhs-status">正在读取发布包…</div></div>
    </div>
  </div>`;
}

// --------------------------------------------------------------------------
// 小红书发布面板：平台规格校验 + 一键预填（浏览器填好，停在发布前）
// --------------------------------------------------------------------------
async function loadPublishPanel(tid, { silent = false } = {}) {
  const box = app.querySelector("#xhs-publish");
  if (!box) return null;
  let d;
  try { d = await api(`/api/tasks/${tid}/xhs-package`); }
  catch (e) {
    if (!silent) box.innerHTML = `<div class="xhs-status err">发布包读取失败：${esc(e.message)}</div>`;
    return null;
  }
  // 预定时间以任务上存的为准：改了即时落库，重渲染直接读服务端值，不做本地保留
  box.innerHTML = publishPanelHTML(d);
  wirePublishPanel(tid, d);
  if (d.status && d.status.running) schedulePublishPoll(tid);
  return d;
}

let pubPollTimer = null;
function schedulePublishPoll(tid) {
  clearTimeout(pubPollTimer);
  pubPollTimer = setTimeout(() => loadPublishPanel(tid, { silent: true }), 2500);
}

function publishPanelHTML(d) {
  const st = d.status || {};
  const rows = [
    { ok: d.title_len > 0 && d.title_len <= d.title_max,
      text: `标题 ${d.title_len}/${d.title_max} 字`, hint: d.title ? esc(d.title) : "还没有成品文案" },
    { ok: d.body_len > 0 && d.body_len <= d.body_max,
      text: `正文 ${d.body_len}/${d.body_max} 字`, hint: "" },
    { ok: d.tag_count >= 3 && d.tag_count <= 12,
      text: `话题 ${d.tag_count} 个（平台建议 3~5）`, hint: "" },
  ];
  (d.checks || []).forEach(c => rows.push({ ok: c.ok, text: c.label, hint: (c.problems || []).join("；") }));

  const statusText = {
    launching: "正在打开浏览器…", need_login: st.message || "等待扫码登录",
    logged_in: "登录成功…", uploading: st.message || "正在上传图片",
    filling: st.message || "正在填标题与正文", ready: "✅ 已在浏览器里填好，核对后自己点「发布」",
    warn: "⚠️ " + (st.message || "填完但回读对不上，请人工看一眼"),
    error: "❌ " + (st.message || "预填失败"), inspected: "已导出发布页 DOM，可用来校准选择器",
  }[st.stage] || (st.message || "还没预填过");

  return `
    <div class="xhs-pub-head">
      <h3>🚀 发布到小红书</h3>
      <span class="xhs-pub-sub">预填只把内容填进创作服务平台，<b>不会自动点发布</b></span>
    </div>
    <ul class="xhs-checks">
      ${rows.map(r => `<li class="${r.ok ? "ok" : "warn"}">
        <span class="xhs-dot">${r.ok ? "✓" : "!"}</span>${esc(r.text)}
        ${r.hint ? `<span class="xhs-hint">${r.hint}</span>` : ""}
      </li>`).join("")}
    </ul>
    ${(d.blockers && d.blockers.length) ? `<div class="xhs-blockers">${d.blockers.map(b => `<p>· ${esc(b)}</p>`).join("")}</div>` : ""}
    ${scheduleHTML(d)}
    <div class="xhs-actions">
      <button class="btn primary" id="xhs-run" ${d.ready ? "" : "disabled"}
        title="${d.ready ? "打开 Chrome，自动上传封面并填好标题/正文/话题，停在发布前" : "先把上面的问题处理掉"}">🚀 预填到小红书</button>
      <button class="btn" id="xhs-inspect" title="导出创作服务平台发布页的 DOM 与截图，用于校准选择器">🔍 校准选择器</button>
      <button class="btn" id="xhs-export" title="把标题/正文/话题/图片清单导到工作区 publish/，手动粘贴用">📦 打开发布包</button>
    </div>
    <div class="xhs-status ${st.stage === "error" ? "err" : (st.stage === "ready" ? "ok" : "")}">
      ${esc(statusText)}${st.updated_at ? ` <span class="xhs-time">${esc(st.updated_at)}</span>` : ""}
    </div>
    ${!d.script_ok ? `<div class="xhs-status err">预填脚本或 node 不可用，请检查 scripts/xhs-prefill.mjs 与 node 安装</div>` : ""}`;
}

function wirePublishPanel(tid, d) {
  const q = s => app.querySelector(s);
  const runBtn = q("#xhs-run");
  if (runBtn) runBtn.onclick = async () => {
    runBtn.disabled = true; runBtn.textContent = "正在拉起浏览器…";
    try {
      // 定时时间已经存在任务上，这里不重复传，服务端预填时自动带上
      await api(`/api/tasks/${tid}/xhs-prefill`, { method: "POST",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({}) });
      toast(d.scheduled_at ? `🚀 已在 Chrome 里填报，定时设为 ${d.scheduled_at}`
                           : "🚀 已在 Chrome 里打开小红书，正在自动填报");
      loadPublishPanel(tid);
    } catch (e) {
      alert("预填失败：" + (e.message || e));
      runBtn.disabled = false; runBtn.textContent = "🚀 预填到小红书";
    }
  };
  const inspectBtn = q("#xhs-inspect");
  if (inspectBtn) inspectBtn.onclick = async () => {
    inspectBtn.disabled = true;
    try {
      await api(`/api/tasks/${tid}/xhs-prefill`, { method: "POST",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ inspect: true }) });
      toast("🔍 已打开浏览器并导出发布页 DOM 到 data/xhs-debug/");
      loadPublishPanel(tid);
    } catch (e) { alert("导出失败：" + (e.message || e)); inspectBtn.disabled = false; }
  };
  const exportBtn = q("#xhs-export");
  if (exportBtn) exportBtn.onclick = async () => {
    try {
      const r = await api(`/api/tasks/${tid}/xhs-export`, { method: "POST" });
      toast("📦 发布包已导出并在访达打开");
    } catch (e) { alert("导出失败：" + (e.message || e)); }
  };

  // 发布设置：改了即时存到任务上（刷新/重开都还在）
  const saveSettings = async (patch, okMsg) => {
    try {
      await api(`/api/tasks/${tid}/xhs-settings`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      toast(okMsg);
      loadPublishPanel(tid);
    } catch (e) { alert("保存设置失败：" + (e.message || e)); loadPublishPanel(tid); }
  };
  const schedInput = q("#xhs-sched-at");
  if (schedInput) schedInput.onchange = () => {
    const v = (schedInput.value || "").replace("T", " ");
    saveSettings({ schedule: v }, v ? `⏰ 预定发布时间已设为 ${v}` : "已清除预定发布时间");
  };
  const clearBtn = q("#xhs-sched-clear");
  if (clearBtn) clearBtn.onclick = () => saveSettings({ schedule: "" }, "已清除预定发布时间");
  app.querySelectorAll("[data-sched-quick]").forEach(btn => {
    const v = quickWhen(btn.dataset.schedQuick);
    btn.onclick = () => saveSettings({ schedule: v }, `⏰ 预定发布时间已设为 ${v}`);
  });
  const collInput = q("#xhs-coll");
  if (collInput) collInput.onchange = () => {
    const v = (collInput.value || "").trim();
    saveSettings({ collection: v }, v ? `合集设为「${v}」` : "已关闭「加入合集」");
  };
  const ctSel = q("#xhs-ct");
  if (ctSel) ctSel.onchange = () => {
    const v = ctSel.value || "";
    saveSettings({ content_type: v }, v ? `内容类型声明设为「${v}」` : "已清除内容类型声明");
  };
  const origBox = q("#xhs-original");
  if (origBox) origBox.onchange = async () => {
    const on = origBox.checked;
    if (on && !confirm("声明原创＝对外主张这篇是你原创首发。\n\n前提：本篇正文、封面确实都由你原创首发（同一篇别再发别的平台）。\n平台条款写明「如滥用声明，将驳回并予以相关处置」。\n\n确认要打开吗？")) {
      origBox.checked = false;
      return;
    }
    saveSettings({ original: on }, on ? "✔ 已打开原创声明（预填时会勾上）" : "已关闭原创声明");
  };
}

/** "YYYY-MM-DD HH:MM"（本地时区），给快捷按钮用 */
function fmtWhen(d) {
  const p = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}
function quickWhen(kind) {
  const now = new Date();
  const at = (dayOffset, hour, minute) => {
    const d = new Date(now.getFullYear(), now.getMonth(), now.getDate() + dayOffset, hour, minute, 0, 0);
    return fmtWhen(d);
  };
  if (kind === "tonight") return now.getHours() < 20 ? at(0, 20, 0) : at(1, 20, 0);
  if (kind === "tomorrow-morning") return at(1, 9, 0);
  return at(1, 20, 0);
}

/** 成品 tab 里的「预定发布时间」选择器 */
function scheduleHTML(d) {
  const at = d.scheduled_at || "";
  const now = new Date();
  const tonightPast = now.getHours() >= 20;
  const coll = d.collection || "";
  const ct = d.content_type || "";
  const CT_OPTIONS = ["", "笔记含AI合成内容", "虚构演绎，仅供娱乐", "内容包含营销广告", "内容来源声明"];
  return `
    <div class="xhs-schedule">
      <div class="xhs-sched-head">
        <span class="xhs-sched-title">⏰ 预定发布时间</span>
        <span class="xhs-sched-state">${at
          ? `已设定 <b>${esc(at)}</b> · 预填时自动填进平台的「定时发布」`
          : "未设定 · 预填后你自己点「发布」"}</span>
      </div>
      <div class="xhs-sched-row">
        <input type="datetime-local" id="xhs-sched-at" step="60" value="${esc(at.replace(" ", "T"))}">
        <button class="btn mini" data-sched-quick="tonight">今晚 20:00${tonightPast ? "（明天）" : ""}</button>
        <button class="btn mini" data-sched-quick="tomorrow-morning">明早 09:00</button>
        <button class="btn mini" data-sched-quick="tomorrow">明晚 20:00</button>
        <button class="btn mini" id="xhs-sched-clear" ${at ? "" : "disabled"}>清除</button>
      </div>
      <div class="xhs-hint">改完即时存到任务上，刷新/重开都还在。平台只允许提前约两周；日历里点不到的日期，预填时会明确报错。</div>

      <div class="xhs-sched-head" style="margin-top:14px">
        <span class="xhs-sched-title">⚙️ 内容设置</span>
        <span class="xhs-sched-state">预填时自动在平台上选好</span>
      </div>
      <div class="xhs-sched-row">
        <label class="xhs-lbl" for="xhs-coll">加入合集</label>
        <input type="text" id="xhs-coll" list="xhs-coll-list" value="${esc(coll)}" placeholder="留空＝不加入合集">
        <datalist id="xhs-coll-list"><option value="威士忌评鉴笔记"></option></datalist>
        <label class="xhs-lbl" for="xhs-ct">内容类型声明</label>
        <select id="xhs-ct">
          ${CT_OPTIONS.map(o => `<option value="${esc(o)}" ${o === ct ? "selected" : ""}>${o ? esc(o) : "（不声明）"}</option>`).join("")}
        </select>
      </div>
      <div class="xhs-sched-row">
        <label class="xhs-lbl xhs-orig">
          <input type="checkbox" id="xhs-original" ${d.original ? "checked" : ""}>
          原创声明
        </label>
        <span class="xhs-hint">默认关。打开前请确认本篇正文/封面都由你原创首发；平台条款：滥用声明会被驳回并予处置。</span>
      </div>
      <div class="xhs-hint">AI 封面按平台要求声明「笔记含AI合成内容」——这条也是你自己规则库 R14（必选标签与标识缺口）的要求。</div>
    </div>`;
}

// 按当前 tab 统一应用一次 active：任何 pane 漏写 active 都会让整块内容隐藏（表现为「下面一片空白」）
function applyActiveTab(state) {
  let t = state.tab || "copy";
  // 容错：历史会话里可能残留已被删除的 tab（如 cover2/cover3/coveralt），回落到文案创作，
  // 否则所有 pane 都不 active → 整块内容空白
  if (!app.querySelector(`.tab-pane[data-pane="${t}"]`)) { t = "copy"; state.tab = t; }
  app.querySelectorAll(".tab").forEach(x => x.classList.toggle("active", x.dataset.tab === t));
  app.querySelectorAll(".tab-pane").forEach(p => p.classList.toggle("active", p.dataset.pane === t));
}

function isDetailTypingTarget(el) {
  if (!el || el === document.body || el === document.documentElement) return false;
  if (el.isContentEditable) return true;
  const tag = (el.tagName || "").toLowerCase();
  if (tag === "textarea" || tag === "select") return true;
  if (tag === "input") {
    const type = (el.type || "text").toLowerCase();
    // 复选/按钮不吃左右键；文字、数字、滑杆聚焦时把方向键留给输入本身
    return !["hidden", "button", "submit", "checkbox", "radio", "file", "image", "reset", "color"].includes(type);
  }
  return false;
}

function bindDetailTabKeys() {
  if (bindDetailTabKeys.bound) return;
  bindDetailTabKeys.bound = true;
  document.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    if (e.defaultPrevented || e.metaKey || e.ctrlKey || e.altKey) return;
    if (!routeTaskId()) return;
    const modal = document.getElementById("modal");
    if (modal && !modal.classList.contains("hidden")) return;
    if (isDetailTypingTarget(e.target) || isDetailTypingTarget(document.activeElement)) return;
    const tabs = [...app.querySelectorAll(".tabbar .tab")];
    if (tabs.length < 2) return;
    const cur = tabs.findIndex(t => t.classList.contains("active"));
    const dir = e.key === "ArrowRight" ? 1 : -1;
    const next = tabs[(Math.max(cur, 0) + dir + tabs.length) % tabs.length];
    if (!next) return;
    e.preventDefault();
    next.click();
  });
}

function wireTabs(tid, state, onShow) {
  applyActiveTab(state);
  app.querySelectorAll(".tab").forEach(b => b.onclick = () => {
    const t = b.dataset.tab;
    state.tab = t;
    app.querySelectorAll(".tab").forEach(x => x.classList.toggle("active", x.dataset.tab === t));
    app.querySelectorAll(".tab-pane").forEach(p => p.classList.toggle("active", p.dataset.pane === t));
    if (onShow) onShow(t);
  });
  bindDetailTabKeys();
}

// ------- 语音转写 tab：审核/修订转写文字 + 初步评鉴笔记整理（含创作方向） -------
function transcriptPaneHTML(task, tid, copies, tidyJob) {
  const pick = (task && task.source_pick) || null;
  const src = (copies || []).find(c => (c.note || "") === "转写来源");
  const raw = (copies || []).find(c => (c.note || "") === "语音转写 · 原始识别");
  const orig = (copies || []).find(c => (c.note || "") === "原始品饮文案");
  const tidy = (copies || []).find(c => (c.note || "") === "语音转写 · 初步整理");
  const proof = (copies || []).find(c => (c.note || "") === "语音转写 · 校对改动");
  const pend = (copies || []).find(c => (c.note || "") === "语音转写 · 待确认");
  const ans = (copies || []).find(c => (c.note || "") === "语音转写 · 待确认答复");
  const noteBody = (copies || []).find(c => (c.note || "") === "便签正文");
  const noteBodyChars = noteBody ? String(noteBody.body || "").replace(/^（便签页自带的文字[^\n]*\n+/, "").trim().length : 0;
  const chars = orig ? (orig.body || "").length : 0;
  return `<div class="tab-pane ${viewState(tid).tab === "transcript" ? "active" : ""}" data-pane="transcript">
    <div class="sec-note">
      <b>这里是出稿的输入。</b>你审核/修订过的转写文字 + 下面的初步整理（含「我的创作方向」）会一起喂给
      「📝 文案创作」里的「内容分析创作」。改完记得点保存。
    </div>
    <h2>关联商品库商品</h2>
    <div class="sec-note">
      从你的商品库挑这一支，<b>商品库里存的参数（酒厂 / 装瓶商 / 年份 / 度数 / 桶型 / WB 号）会直接成为出稿的权威参数</b>，
      不用再靠口述里猜；<b>「🔄 重新校对 + 整理」也会拿这些参数去纠口述里读错的年份 / 度数 / 桶型</b>。
      没关联也不影响出稿，只是参数会缺。
    </div>
    ${productBlockHTML(task, tid)}

    <div class="tr-meta">
      <span>来源：<code>${esc((src && src.body) || "（未记录）")}</code></span>
      <span>转写 ${chars} 字</span>
      ${pick ? `<span class="note-badge" title="${esc(pick.note || "")}">${pick.pick === "note" ? "📄 原文取自便签正文" : "🎙 原文取自录音稿"}</span>` : ""}
      ${noteBody ? `<span>便签正文 ${noteBodyChars} 字</span>
        <button class="btn mini" id="tr-merge-body"
          title="把便签页自带的文字并进原文：逐句去重，只补音频里没有的句子">➕ 把便签正文并进原文</button>` : ""}
      ${raw ? `<button class="btn mini" id="tr-restore">↩ 恢复原始识别</button>` : ""}
    </div>
    ${pick ? `<div class="sec-note">
      <b>原文取自：${pick.pick === "note" ? "便签正文" : "录音稿"}</b>
      <span class="dim">（录音稿 ${pick.asr_chars || 0} 字 · 便签正文 ${pick.body_chars || 0} 字；${esc(pick.note || "")}）</span>
      ${pick.pick === "note" ? `<br><b>录音稿明显更短</b>（分享页音频常被截断），所以按「谁完整用谁」取了正文；较短的录音稿已存成「语音稿（较短，未采用）」材料备查。` : ""}
    </div>` : ""}
    ${noteBody ? `<div class="sec-note">
      <b>这条便签页里还有 ${noteBodyChars} 字自带文字</b>（可能是纯文案、也可能只是手机端对同一段录音的粗转写）。
      默认只放在「正文素材」里当参考，<b>不自动并进原文</b>——粗转写字面更差，混进来等于同一段话念两遍。
      要让它参与出稿就点上面的「➕ 把便签正文并进原文」（会逐句去重）。
    </div>` : ""}

    <h2>校对版（出稿用这份 · 可再手改）</h2>
    <div class="sec-note">
      转写完成后自动做过一次<b>错别字校对</b>（同音字、酒厂名、桶型、风味词）
      ${task.product ? "，并拿<b>已关联的商品库参数</b>纠正了口述里读错的参数" : "（关联商品库后，重跑校对会连参数一起纠）"}，并留了原始识别档。
      下面这份就是「内容分析创作」真正读的输入——你可以继续手动改，改完点保存。
    </div>
    <textarea class="edit-body-box tr-box" id="tr-text" rows="14">${esc((orig && orig.body) || "")}</textarea>
    <div class="tr-actions">
      <button class="btn primary" id="tr-save">💾 保存校对版</button>
      <span class="sem-status" id="tr-status"></span>
    </div>
    ${proof ? `<h2>这次改了哪些字（供逐条核对）</h2>
      <pre class="tr-proof">${esc(proof.body || "")}</pre>` : ""}
    ${raw ? `<details class="tr-raw"><summary>原始识别（ASR 原样，只读）</summary>
      <pre class="tr-proof">${esc(raw.body || "")}</pre></details>` : ""}

    <h2>初步评鉴笔记整理（可编辑）</h2>
    <div class="sec-note">
      这份是转写完成后自动整理出来的（口语 → 结构化 + 提取你说的创作方向），供你校对。
      点「🔄 重新整理」会拿当前的转写重新生成一遍。<b>出稿时会遵守里面「我的创作方向」的要求。</b>
    </div>
    <textarea class="edit-body-box tr-box" id="tidy-text" rows="16"
      placeholder="（还没有整理稿：点下面的「🔄 重新校对 + 整理」，或等自动整理跑完）">${esc((tidy && tidy.body) || "")}</textarea>
    <div class="tr-actions">
      <button class="btn" id="tidy-save" ${tidy ? "" : "disabled"}>💾 保存整理</button>
      <button class="btn" id="tidy-run">🔄 重新校对 + 整理</button>
      <span class="sem-status" id="tidy-status">${tidyJob ? (tidyJob.stage || "整理中…") : ""}</span>
    </div>

    <h2>待确认项（你答复后，出稿以此为准）</h2>
    <div class="sec-note">
      整理时拿不准、需要<b>你本人拍板</b>的点（识别可疑处、自相矛盾处）。逐条填答复并保存——
      出稿时你的答复**优先级最高**，与整理稿冲突以你为准。
      如果答案是某个词的正确写法，建议同时在上面「校对版」里改掉。
    </div>
    ${pendListHTML(pend, ans)}
  </div>`;
}

// 待确认项：从材料行解析 + 渲染成逐条输入框
function pendItemsOf(pend) {
  if (!pend) return [];
  return (pend.body || "").split("\n").map(l => l.replace(/^\s*-\s*/, "").trim()).filter(Boolean);
}
function pendAnswersOf(ans) {
  const map = {};
  if (!ans) return map;
  let q = null;
  (ans.body || "").split("\n").forEach(line => {
    const mq = line.match(/^\s*-\s*问：(.+)$/), ma = line.match(/^\s*答：(.+)$/);
    if (mq) q = mq[1].trim();
    else if (ma && q) { map[q] = ma[1].trim(); q = null; }
  });
  return map;
}
function pendListHTML(pend, ans) {
  const items = pendItemsOf(pend), answers = pendAnswersOf(ans);
  if (!items.length) {
    return `<div class="no-cards">${pend ? "本次没有待确认项 🎉" : "（还没生成待确认清单：点上面的「🔄 重新校对 + 整理」）"}</div>`;
  }
  const done = items.filter(q => answers[q]).length;
  return `<div class="pend-list" data-items="${esc(JSON.stringify(items))}">
    ${items.map((q, i) => `<div class="pend-row">
      <div class="pend-q">${i + 1}. ${esc(q)}</div>
      <input class="pend-a" placeholder="你的答复（留空=还没答）" value="${esc(answers[q] || "")}">
    </div>`).join("")}
    <div class="tr-actions">
      <button class="btn primary" id="ans-save">💾 保存答复</button>
      <button class="btn" id="ans-analyze" title="先把答复存好，再拿原文做内容分析创作（六段候选 + 封面物料）">🧠 保存答复并内容分析创作</button>
      <span class="sem-status" id="ans-status">已答复 ${done}/${items.length}</span>
    </div>
    <div class="sem-status" id="ans-analyze-status"></div>
  </div>`;
}

function productBlockHTML(task, tid) {
  const p = task.product;
  if (p) {
    return `<div class="prod-linked">
      <div class="prod-head">✅ 已关联商品 #${p.id}：<b>${esc(p.name || "")}</b>
        <button class="btn mini danger" id="prod-unlink">解除关联</button></div>
      ${productShotsHTML(p, tid)}
      <pre class="tr-proof">${esc(p.facts || "")}</pre>
    </div>`;
  }
  return `<div class="prod-picker">
    <div class="prod-search">
      <input class="edit-title-input" id="prod-q" placeholder="搜商品库：酒款名 / 酒厂 / 商品编码 / WB 号"
        value="${esc(task.name || "")}">
      <button class="btn" id="prod-find">🔍 搜索</button>
      <span class="sem-status" id="prod-status"></span>
    </div>
    <div id="prod-results"></div>
  </div>`;
}

// 商品库商品的图：主图 + Whiskybase 截图。点击放大交给文档级的 .prod-shot / .prod-thumb 代理
// tid 给了才出「用作酒主体图」按钮（新建任务时还没有任务，用不了）
function shotAttrs(s) {
  return `data-url="${esc(s.url)}" data-name="${esc(s.label + " · " + s.file)}" data-path="${esc(s.path)}"`;
}

function productShotsHTML(p, tid) {
  const shots = (p && p.images) || [];
  if (!shots.length) {
    return `<div class="no-cards">商品库里没有这支的图（pending_products 里没有 ${
      p && p.whiskybase_id ? "WB" + esc(String(p.whiskybase_id)) + " 的图" : "WB 号，认不出图"}）</div>`;
  }
  return `<div class="prod-shots">${shots.map(s => `
    <figure class="prod-shot" ${shotAttrs(s)} title="${esc(s.file)}">
      <img src="${esc(s.url)}" alt="" loading="lazy">
      <figcaption>${esc(s.label)}</figcaption>
      ${tid ? `<button class="btn mini prod-bottle" data-tid="${tid}" data-pid="${p.id}" data-key="${esc(s.key)}"
        title="把这张复制进工作区并绑成生图参考图">用作酒主体图</button>` : ""}
    </figure>`).join("")}</div>`;
}

function prodRowHTML(p) {
  const shots = p.images || [];
  const main = shots.find(s => s.key === "main");
  // 主图只有页面截图时，46px 的小图看不出酒（整页截图缩这么小就是一片白）→ 只给个标记
  const bottle = main && main.kind !== "whiskybase" ? main : null;
  const onlyShot = !bottle && shots.some(s => s.kind === "whiskybase");
  return `<div class="prod-row">
    ${bottle ? `<img class="prod-thumb" src="${esc(bottle.url)}" alt="" loading="lazy"
                title="${esc(bottle.label)}" ${shotAttrs(bottle)}>`
      : `<span class="prod-thumb none" title="${onlyShot ? "只有 Whiskybase 页面截图，没有瓶身图" : "商品库里没有这支的图"}">${onlyShot ? "📄" : "—"}</span>`}
    <div class="prod-info">
      <b>#${p.id} ${esc(p.name || "")}</b>
      <span class="prod-meta">${esc(p.distillery || "—")} · ${esc(p.abv || "—")} · ${esc(p.cask_type || "—")}${p.whiskybase_id ? " · WB " + esc(p.whiskybase_id) : ""}
        ${onlyShot ? " · 📄 只有页面截图" : ""}</span>
    </div>
    <button class="btn mini" data-link="${p.id}">关联</button>
  </div>`;
}

function wireProduct(tid) {
  const find = document.querySelector("#prod-find");
  const unlink = document.querySelector("#prod-unlink");
  const st = () => document.querySelector("#prod-status");
  const setSt = (t, err) => { const el = st(); if (el) { el.className = "sem-status" + (err ? " error" : ""); el.textContent = t || ""; } };

  if (unlink) unlink.onclick = async () => {
    if (!confirm("解除与商品库商品的关联？（任务上的酒厂/WB 号不会被清掉）")) return;
    try {
      await api(`/api/tasks/${tid}/product`, { method: "DELETE" });
      toast("已解除关联");
      renderTask(tid, true);
    } catch (e) { alert("解除失败：" + (e.message || e)); }
  };

  const search = async () => {
    const q = ((document.querySelector("#prod-q") || {}).value || "").trim();
    setSt("搜索中…");
    let r;
    try { r = await api(`/api/products?q=${encodeURIComponent(q)}`); }
    catch (e) { setSt("搜索失败：" + (e.message || e), true); return; }
    const box = document.querySelector("#prod-results");
    if (!box) return;
    if (!r.items || !r.items.length) { box.innerHTML = `<div class="no-cards">没搜到商品（换个关键词，或用商品编码 / WB 号）</div>`; setSt(""); return; }
    box.innerHTML = r.items.map(prodRowHTML).join("");
    setSt(`找到 ${r.items.length} 条，点「关联」把参数接到这条任务上`);
    box.querySelectorAll("[data-link]").forEach(b => b.onclick = async () => {
      b.disabled = true; b.textContent = "关联中…";
      try {
        const res = await api(`/api/tasks/${tid}/product`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ product_id: +b.dataset.link }),
        });
        toast(`✅ 已关联「${res.product.name}」，参数已接到任务上`);
        renderTask(tid, true);
      } catch (e) { setSt("关联失败：" + (e.message || e), true); b.disabled = false; b.textContent = "关联"; }
    });
  };
  if (find) find.onclick = search;
  const q = document.querySelector("#prod-q");
  if (q) q.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); search(); } };
  if (q && !task_product_linked_cached) search();     // 打开就按任务名先搜一遍
}

let task_product_linked_cached = false;   // 有商品关联时不自动搜（避免多余请求）

// 板块级「重新生成」：只带该板块的规则 + 可选的偏向输入
function wireSectionRegen(tid, secData) {
  document.querySelectorAll("[data-regen]").forEach(btn => {
    const key = btn.dataset.regen;
    btn.onclick = async () => {
      if (btn.dataset.busy === "1") return;
      const group = (secData || []).find(g => g.key === key);
      const hintEl = document.querySelector(`[data-hint-for="${key}"]`);
      const hint = ((hintEl && hintEl.value) || "").trim();
      const n = group ? group.cands.length : 0;
      if (n && !confirm(`重新生成「${group.label}」会替换现有的 ${n} 条候选。\n（旧内容会留在该任务的 workspace/analysis 报告里）\n\n偏向：${hint || "（未填）"}\n\n继续吗？`)) return;
      const st = document.querySelector(`[data-regen-status="${key}"]`);
      const setSt = (t, err) => { if (st) { st.className = "sem-status sec-regen-status" + (err ? " error" : ""); st.textContent = t || ""; } };
      const seq0 = NAV_SEQ;
      btn.dataset.busy = "1"; btn.disabled = true;
      setSt("已提交，排队中…");
      let jobId;
      try {
        const r = await api(`/api/tasks/${tid}/section/${key}/regen`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ hint }),
        });
        jobId = r.job_id;
      } catch (e) {
        setSt("触发失败：" + (e.message || e), true);
        btn.dataset.busy = "0"; btn.disabled = false; return;
      }
      const poll = async () => {
        let s;
        try { s = await api(`/api/regen/${jobId}`); }
        catch (e) {
          setSt("查询失败：" + (e.message || e), true);
          btn.dataset.busy = "0"; btn.disabled = false; return;
        }
        if (s.status === "done") {
          bgSettle(tid, `✅ 「${group ? group.label : key}」已重生成 ${s.count} 条（替换 ${s.replaced} 条）`, seq0);
        } else if (s.status === "error") {
          setSt("出错：" + (s.message || "未知") + (s.stderr ? " ｜ " + String(s.stderr).slice(0, 160) : ""), true);
          btn.dataset.busy = "0"; btn.disabled = false;
        } else {
          setSt(s.stage || "生成中…");
          setTimeout(poll, 4000);
        }
      };
      poll();
    };
  });
}

function wireTranscript(tid, copies, tidyJob) {
  const orig = (copies || []).find(c => (c.note || "") === "原始品饮文案");
  const tidy = (copies || []).find(c => (c.note || "") === "语音转写 · 初步整理");
  const raw = (copies || []).find(c => (c.note || "") === "语音转写 · 原始识别");
  const st = document.querySelector("#tr-status");
  const ts = document.querySelector("#tidy-status");
  const setSt = (el, txt, err) => { if (el) { el.className = "sem-status" + (err ? " error" : ""); el.textContent = txt || ""; } };

  const saveBtn = document.querySelector("#tr-save");
  if (saveBtn) saveBtn.onclick = async () => {
    const text = (document.querySelector("#tr-text") || {}).value || "";
    if (!text.trim()) return setSt(st, "转写内容不能为空", true);
    saveBtn.disabled = true;
    try {
      const r = await api(`/api/tasks/${tid}/transcript`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text }),
      });
      setSt(st, `✅ 已保存（${r.chars} 字）${r.archived_raw ? " · 原始识别已留档，可随时恢复" : ""}`);
      toast("✅ 转写已保存，出稿就用这份");
      renderTask(tid, true);
    } catch (e) { setSt(st, "保存失败：" + (e.message || e), true); }
    saveBtn.disabled = false;
  };

  const restoreBtn = document.querySelector("#tr-restore");
  if (restoreBtn) restoreBtn.onclick = async () => {
    if (!raw) return;
    if (!confirm("用「原始识别留档」覆盖现在的转写？当前改动会丢失。")) return;
    try {
      await api(`/api/tasks/${tid}/transcript`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: raw.body || "" }),
      });
      toast("↩ 已恢复原始识别");
      renderTask(tid, true);
    } catch (e) { setSt(st, "恢复失败：" + (e.message || e), true); }
  };

  // 把便签正文并进原文（逐句去重）：音频转写正常时默认不自动并，点了才合
  const mergeBodyBtn = document.querySelector("#tr-merge-body");
  if (mergeBodyBtn) mergeBodyBtn.onclick = async () => {
    mergeBodyBtn.disabled = true;
    mergeBodyBtn.textContent = "并入中…";
    try {
      const r = await api(`/api/tasks/${tid}/merge-note-body`, { method: "POST" });
      if (r.added) toast(`✅ 已把便签正文并进原文（补 ${r.added} 句，跳过 ${r.dup || 0} 句重复，现 ${r.chars} 字）`);
      else toast("便签正文和原文内容重复，没有并入");
      renderTask(tid, true);
    } catch (e) {
      setSt(document.querySelector("#tr-status"), "并入失败：" + (e.message || e), true);
      mergeBodyBtn.disabled = false;
      mergeBodyBtn.textContent = "➕ 把便签正文并进原文";
    }
  };

  const tidySave = document.querySelector("#tidy-save");
  if (tidySave && tidy) tidySave.onclick = async () => {
    const text = (document.querySelector("#tidy-text") || {}).value || "";
    tidySave.disabled = true;
    try {
      await api(`/api/materials/${tidy.id}`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ body: text }),
      });
      setSt(ts, "✅ 整理稿已保存");
      toast("✅ 初步整理已保存");
    } catch (e) { setSt(ts, "保存失败：" + (e.message || e), true); }
    tidySave.disabled = false;
  };

  task_product_linked_cached = !!document.querySelector(".prod-linked");
  wireProduct(tid);

  // 待确认答复：保存与「保存并开始内容创作」共用这一段
  async function savePendingAnswers() {
    const box = document.querySelector(".pend-list");
    if (!box) return { ok: false, message: "没找到答复表单" };
    let items;
    try { items = JSON.parse(box.dataset.items || "[]"); } catch (e) { items = []; }
    const answers = [...box.querySelectorAll(".pend-row")].map((row, i) => ({
      q: items[i] || "", a: (row.querySelector(".pend-a") || {}).value || "",
    }));
    const r = await api(`/api/tasks/${tid}/answers`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ answers }),
    });
    return { ok: true, answered: r.answered || 0, total: items.length };
  }

  const ansSave = document.querySelector("#ans-save");
  if (ansSave) ansSave.onclick = async () => {
    ansSave.disabled = true;
    try {
      const r = await savePendingAnswers();
      setSt(document.querySelector("#ans-status"),
            r.answered ? `✅ 已保存 ${r.answered}/${r.total} 条答复（出稿会遵守）`
                       : "已清空答复（一条都没填）");
      toast(r.answered ? `✅ 已保存 ${r.answered} 条答复，出稿以此为准` : "答复为空，已清空");
    } catch (e) {
      setSt(document.querySelector("#ans-status"), "保存失败：" + (e.message || e), true);
    }
    ansSave.disabled = false;
  };

  // 「保存答复 → 直接开始内容分析创作」：答完问题就走这一下，不用再切 tab
  const ansAnalyze = document.querySelector("#ans-analyze");
  if (ansAnalyze) ansAnalyze.onclick = async () => {
    if (ansAnalyze.dataset.busy === "1") return;
    const aSt = document.querySelector("#ans-analyze-status");
    const setA = (t, err) => {
      if (!aSt) return;
      aSt.className = "sem-status" + (err ? " error" : "");
      aSt.textContent = t || "";
    };
    ansAnalyze.dataset.busy = "1"; ansAnalyze.disabled = true;
    setA("正在保存答复…");
    try {
      const r = await savePendingAnswers();
      setSt(document.querySelector("#ans-status"),
            r.answered ? `✅ 已保存 ${r.answered}/${r.total} 条答复（出稿会遵守）` : "答复为空，已清空");
    } catch (e) {
      setA("答复保存失败：" + (e.message || e), true);
      ansAnalyze.dataset.busy = "0"; ansAnalyze.disabled = false;
      return;
    }
    // 已有候选就得确认（重做会替换旧候选）
    const btn = document.querySelector("#run-analyze");
    const has = !!(btn && btn.dataset.has === "1");
    if (has) {
      ansAnalyze.dataset.busy = "0"; ansAnalyze.disabled = false;
      if (!confirm("该任务已有分段候选。\n\n「确定」= 删掉现有候选并按原文重新分析\n「取消」= 不重做")) return;
      ansAnalyze.dataset.busy = "1"; ansAnalyze.disabled = true;
    }
    const res = await startContentAnalyze(tid, {
      force: has,
      research: !!(document.querySelector("#an-research") || {}).checked,
      setStatus: setA,
    });
    if (res.ok) toast("✅ 内容分析创作完成，去「📝 文案创作」看六段候选");
    ansAnalyze.dataset.busy = "0"; ansAnalyze.disabled = false;
  };

  const runBtn = document.querySelector("#tidy-run");
  if (runBtn) runBtn.onclick = async () => {
    if (runBtn.dataset.busy === "1") return;
    runBtn.dataset.busy = "1"; runBtn.disabled = true;
    setSt(ts, "已提交，排队中…");
    try {
      const r = await api(`/api/tasks/${tid}/tidy`, { method: "POST" });
      watchTidy(tid, r.job_id);
    } catch (e) {
      setSt(ts, "触发失败：" + (e.message || e), true);
      runBtn.dataset.busy = "0"; runBtn.disabled = false;
    }
  };

  if (tidyJob && tidyJob.job_id) watchTidy(tid, tidyJob.job_id);   // 刷新页面后接回进度
}

const TIDY_WATCH = {};
async function watchTidy(tid, jobId) {
  if (TIDY_WATCH[tid] === jobId) return;
  TIDY_WATCH[tid] = jobId;
  const seq0 = NAV_SEQ;
  const el = () => document.querySelector("#tidy-status");
  const tick = async () => {
    let s;
    try { s = await api(`/api/tidy/${jobId}`); }
    catch (e) { TIDY_WATCH[tid] = null; setSt_(el(), "查询失败：" + (e.message || e), true); return; }
    const box = el();
    if (s.status === "done") {
      TIDY_WATCH[tid] = null;
      bgSettle(tid, "✅ 初步整理完成（已存进「语音转写」tab）", seq0);
      return;
    }
    if (s.status === "error") {
      TIDY_WATCH[tid] = null;
      setSt_(box, "整理失败：" + (s.message || "未知"), true);
      return;
    }
    setSt_(box, s.stage || "整理中…");
    setTimeout(tick, 4000);
  };
  tick();
}

function setSt_(el, txt, err) { if (el) { el.className = "sem-status" + (err ? " error" : ""); el.textContent = txt || ""; } }

// ------- 物料输入面板（生图输入） -------
function wsRel(p, ws) {
  if (!p || !ws) return "";
  return p.indexOf(ws + "/") === 0 ? p.slice(ws.length + 1) : p;
}

// ------- 从文案推导封面文字（文案侧已有内容 → 带进封面物料） -------
function squeeze(s, max = 68) {
  const t = String(s || "").replace(/\s+/g, " ").trim();
  if (t.length <= max) return t;
  // 超长时优先在「分段分隔符」处断句（保持列表完整），其次空格，最后硬截
  const head = t.slice(0, max);
  const seps = ["｜", "|", " · ", "，", "；", ";"];
  let at = -1;
  seps.forEach(sp => { at = Math.max(at, head.lastIndexOf(sp)); });
  if (at < max * 0.5) at = head.lastIndexOf(" ");
  return (at > max * 0.5 ? head.slice(0, at) : head.slice(0, max - 1)) + "…";
}
function firstLine(s) {
  return String(s || "").split("\n").map(x => x.trim()).filter(Boolean)[0] || "";
}
// 越接近目标长度的候选越像「一行摘要」，优先取它
function closest(cands, target) {
  const list = cands.filter(Boolean);
  if (!list.length) return "";
  return list.slice().sort((a, b) => Math.abs(a.length - target) - Math.abs(b.length - target))[0];
}
const PARAM_HINT = /(%\s*vol|vol\b|桶|瓶|蒸馏|装瓶|单桶|Cask|Butt|Barrel|Hogshead|NCF|\bOB\b|年份|酒龄)/i;

/**
 * 封面文字建议值：
 *   主标题   ← 勾选的「标题（钩子）」候选（最后一个＝主标题，与定稿拼接口径一致）
 *   副标题   ← 酒款全名（与主标题重复时退回酒厂名）
 *   小字文案 ← 勾选的「参数信息」候选里最像一行摘要的那条；无则退「风味描述」首行
 * 整篇模式（无分段标注）用当前选中的那篇文案。
 */
function deriveCoverText(task, copies, checkedIds, wholeCopy) {
  const all = copies || [];
  const byId = new Map(all.map(c => [c.id, c]));
  const picked = (checkedIds || []).map(id => byId.get(id)).filter(Boolean);
  const allSect = k => all.filter(c => sectKey(c.note) === k);
  // 标题候选的 title 字段存的是**小标签**（如「选择型钩子」），真标题在 body 首行
  const lineOf = c => (firstLine(c.body) || "").replace(/^\s*\d+\s*[).、]\s*/, "").trim() || (c.title || "").trim();

  // 主标题：听勾选（这是编辑决定，最后一个勾选的标题＝主标题，与定稿拼接口径一致）
  const pickedTitles = picked.filter(c => sectKey(c.note) === "title");
  const titles = pickedTitles.length ? pickedTitles : allSect("title");
  let main = titles.length ? lineOf(titles[titles.length - 1]) : "";
  let small = "";

  // 小字文案：先把「参数信息」里像参数的候选都攒起来，交给服务端按 SMALL-TEXT-RULES.md
  // 归一化并择优（规则只在 app.py 一份，前端不重复实现）
  const params = allSect("params");
  let paramLines = params.map(c => firstLine(c.body)).filter(Boolean);
  if (paramLines.length) {
    small = squeeze(closest(paramLines.filter(l => PARAM_HINT.test(l) || l.length <= 90), 56), 84);
  }
  if (!small) {
    const flavor = allSect("flavor");
    if (flavor.length) small = squeeze(closest(flavor.map(c => firstLine(c.body)), 40), 46);
  }

  if (!main && wholeCopy) {                       // 整篇模式
    main = (wholeCopy.title || "").trim();
    const lines = String(wholeCopy.body || "").split("\n").map(x => x.trim()).filter(Boolean);
    const hit = lines.filter(l => PARAM_HINT.test(l) && l.length <= 130);
    if (hit.length) paramLines = paramLines.concat(hit);
    if (!small) small = squeeze(closest(hit, 52));
  }
  if (!main) main = task.name || "";
  const sub = (task.name && task.name !== main) ? task.name : (task.distillery || "");
  return { main_title: main, sub_title: sub, small_text: small, param_lines: paramLines,
           flavor_words: deriveFlavorWords(all) };
}

/**
 * 用服务端的「小字文案」规则归一化建议值（界面所见＝最终入库值）。
 * 服务端不可用时保留原始候选，保存时 PUT brief 仍会再归一化一次。
 */
async function polishCoverText(sug, task) {
  if (!sug) return sug;
  const cands = (sug.param_lines || []).filter(Boolean);
  if (!cands.length) cands.push(sug.small_text || "");
  if (!cands.some(Boolean)) return sug;
  try {
    const r = await api("/api/small-text", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ candidates: cands, name: task.name || "",
                             sub_title: sug.sub_title || "", distillery: task.distillery || "" }),
    });
    sug.small_text = r.small_text || "";
  } catch (e) { /* 归一化失败：保留原始候选，服务端保存时兜底 */ }
  return sug;
}

/**
 * 风味词（最多 5 个，驱动左下角风味物质）：
 * 从「风味描述」里找「A、B、C、D」这样的连续短词串。
 * 正则会从任意位置起匹配，可能把「标志性的红糖」切成「性的红糖」，
 * 因此按「词长越整齐越好」挑最优的一串，并把被前缀粘住的首项修回去。
 */
function deriveFlavorWords(copies) {
  const texts = (copies || []).filter(c => sectKey(c.note) === "flavor").map(c => c.body || "");
  if (!texts.length) return "";
  const TOKEN = "(?:[\\u4e00-\\u9fff]{2,4}|[A-Za-z][A-Za-z' ]{2,10})";
  const re = new RegExp(TOKEN + "(?:、" + TOKEN + "){2,}", "g");
  let best = null, order = 0;
  texts.forEach(text => {
    (text.match(re) || []).forEach(run => {
      const items = run.split("、").map(x => x.trim()).filter(Boolean);
      order += 1;
      if (items.length < 3) return;
      // 以中间项的词长为参照，修掉首/末项被前后文粘住的情况
      const mid = items.slice(1, -1);
      const midMax = mid.length ? Math.max(...mid.map(x => x.length)) : 2;
      const ref = Math.max(midMax, 2);
      if (items[0].length >= 4 && items[0].length > midMax + 1) {
        items[0] = items[0].slice(-ref);                    // 「性的红糖」→「红糖」
      }
      const lastIdx = items.length - 1;
      if (items[lastIdx].length >= 4 && items[lastIdx].length > midMax + 1) {
        items[lastIdx] = items[lastIdx].slice(0, ref);      // 「咖啡层层」→「咖啡」
      }
      const maxLen = Math.max(...items.map(x => x.length));
      const score = maxLen * 1000 + order;                   // 词长越均匀越好，同分取靠前
      if (!best || score < best.score) best = { items, score };
    });
  });
  return best ? best.items.slice(0, 5).join("、") : "";
}

// 把建议写入物料：overwrite=false 时只补空白字段，绝不覆盖用户已填内容
async function pullCoverText(tid, sug, brief, overwrite) {
  const payload = {};
  ["main_title", "sub_title", "small_text", "flavor_words"].forEach(k => {
    const cur = ((brief && brief[k]) || "").trim();
    if (sug[k] && (overwrite || !cur)) payload[k] = sug[k];
  });
  if (!Object.keys(payload).length) {
    toast("封面文字已填，未覆盖");
    return 0;
  }
  await api(`/api/tasks/${tid}/brief`, {
    method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
  });
  return Object.keys(payload).length;
}

function briefBlockHTML(task, brief, status, images, sug, styleInfo, genCount) {
  const b = brief || {};
  const ws = task.workspace || "";
  const bottle = b.bottle_image || "";
  const bt = images.find(i => i.image_path === bottle);
  // 已关联商品库时，主图可以一键拿来当酒主体图（服务端负责复制进工作区）
  const prodImg = ((task.product || {}).images || []).find(i => i.key === "main");
  const prodMain = prodImg ? Object.assign({ pid: task.product.id }, prodImg) : null;
  const s = sug || {};
  const ph = (k, fallback) => esc(((b[k] || "").trim() ? "" : (s[k] || "")) || fallback);
  const hasSug = !!(s.main_title || s.sub_title || s.small_text);
  return `
  <div class="brief-block">
    <div class="brief-head">
      <h2>生图物料输入</h2>
      <span class="cid-badge" title="唯一内容ID">${esc(task.content_id || "-")}</span>
      ${status && status.complete ? '<span class="ok-badge">物料齐备</span>' : '<span class="warn-badge">物料未齐（需酒主体图 + 主标题）</span>'}
    </div>
    <div class="ws-row">
      <span class="ws-label">工作区</span>
      <code class="ws-path">${esc(ws || "（未分配）")}</code>
      <button class="btn mini" id="ws-copy">📋 复制</button>
      <button class="btn mini" id="ws-reveal">📂 打开</button>
      <button class="btn mini" id="ws-scan">🔄 同步工作区图片</button>
    </div>
    <p class="ws-note">图片生成只允许写入该工作区的 renders/；工作区内所有图片会自动同步到下方「封面素材」。</p>

    <div class="brief-grid">
      <div class="brief-field">
        <label>酒主体图<span class="req">*</span>（生图时作为参考图绑定）</label>
        <div class="bottle-row">
          <div class="bottle-thumb">${bt ? `<img src="${esc(bt.image_url)}" alt="">` : '<span class="ph">未上传</span>'}</div>
          <div class="bottle-side">
            <input type="file" id="f-bottle" accept="image/*" hidden>
            <button class="btn mini" id="btn-bottle">⬆ 上传酒瓶图</button>
            ${prodMain ? `<button class="btn mini prod-bottle" data-tid="${task.id}" data-pid="${prodMain.pid}" data-key="main"
              title="把商品库的${esc(prodMain.label)}（${esc(prodMain.file)}）复制进工作区当参考图">📦 用商品库主图</button>` : ""}
            <div class="hint">${bottle ? esc(wsRel(bottle, ws)) : "上传后落工作区 assets/ · 支持任意图片格式（HEIC/TIFF/BMP 等自动转 JPEG）"}</div>
          </div>
        </div>
      </div>
      <div class="brief-field">
        <label for="f-main">主标题<span class="req">*</span></label>
        <textarea id="f-main" rows="2" placeholder="${ph("main_title", "例：40年/1780，是捡漏还是噱头？")}（回车换行）">${esc(b.main_title || "")}</textarea>
      </div>
      <div class="brief-field">
        <label for="f-sub">副标题</label>
        <textarea id="f-sub" rows="2" placeholder="${ph("sub_title", "选填")}（回车换行）">${esc(b.sub_title || "")}</textarea>
      </div>
      <div class="brief-field wide">
        <label for="f-small">小字文案<span class="req">·酒款参数</span></label>
        <textarea id="f-small" rows="2" placeholder="${ph("small_text", "例：蒸馏 2009｜装瓶 2021｜Sherry Butt #13｜618 瓶｜56.5%vol")}">${esc(b.small_text || "")}</textarea>
        <div class="hint">只写酒款参数，顺序：蒸馏｜装瓶｜酒龄｜桶型 #N｜瓶数｜酒精度。不写酒款名（副标题已写）、不写价格/评分/WB、不写风味词，不加「酒厂 Distillery：」这类标签，≤52 字，结尾不出现「…」。保存时由服务端按 SMALL-TEXT-RULES.md 归一化。</div>
        <div class="hint"><b>需要换行就写 <code>/n</code></b>（例：<code>Bourbon Cask, Ruby Port /n &amp; Wine Cask｜52.0%vol</code>）——封面上的小字会按 <code>/n</code> 断成多行（最多 6 行）；<b>直接敲回车没用</b>，真换行会在保存时被归一化吞掉。没写 <code>/n</code> 又太长时会自动折行。</div>
      </div>
      <div class="brief-field wide">
        <label for="f-flavor">风味词<span class="req">*</span>（驱动左下角的写实风味物质，顿号分隔，最多 5 个）</label>
        <input id="f-flavor" value="${esc(b.flavor_words || "")}" placeholder="${ph("flavor_words", "例：泥煤、烟灰、可可、海盐")}">
      </div>
    </div>

    <p class="brief-pull-hint">
      ${hasSug ? '浅灰字是<em>从文案自动推导</em>的建议值：主标题 ← 勾选的「标题（钩子）」· 副标题 ← 酒款全名 · 小字文案 ← 「参数信息」按规则<em>归一化并择优</em> · 4 风味词 ←「风味描述」里的连续词串。' : '文案侧还没有可用内容，先在「文案创作」里勾选标题与参数信息。'}
    </p>
    <p class="style-note">
      出图风格：<em>${esc((styleInfo && styleInfo.name) || "Zine × 纸感留白")}</em>
      · 比例 ${esc((styleInfo && styleInfo.aspect) || "96:127")}
      · 提示词来自 skill 模板 <code>${esc(styleInfo ? (styleInfo.skill_file || "").split("/").slice(-2).join("/") : "")}</code>
      ${styleInfo && !styleInfo.available ? '<span class="warn-badge">模板文件读不到，已回退内置配方</span>' : ""}
    </p>

    <div class="brief-actions">
      <button class="btn primary" id="brief-save">保存物料</button>
      <button class="btn" id="brief-pull">⬇ 从文案带入</button>
      <button class="btn" id="brief-preview">预览生图提示词</button>
      <select id="gen-mode" class="gen-mode">
        <option value="draft">草稿（快）</option>
        <option value="final">终图 2K</option>
      </select>
      <label class="gen-count-wrap" title="一次抽几张（1–8）">
        <input id="gen-count" class="gen-count" type="number" min="1" max="8" step="1" value="${esc(String(genCount || 1))}">
        <span>张</span>
      </label>
      <button class="btn primary" id="gen-run">🎨 生成封面（落工作区）</button>
    </div>
    <div id="gen-status" class="sem-status"></div>
  </div>`;
}

function wireBrief(tid, task, promptPreview, onDone, sug) {
  const q = s => app.querySelector(s);
  const ws = task.workspace || "";

  const copyBtn = q("#ws-copy");
  if (copyBtn) copyBtn.onclick = async () => {
    try { await navigator.clipboard.writeText(ws); toast("✅ 工作区路径已复制"); }
    catch (e) { alert("复制失败：" + (e.message || e)); }
  };
  const revealBtn = q("#ws-reveal");
  if (revealBtn) revealBtn.onclick = async () => {
    try { await api(`/api/tasks/${tid}/reveal`, { method: "POST" }); }
    catch (e) { alert("打开失败：" + (e.message || e)); }
  };
  const scanBtn = q("#ws-scan");
  if (scanBtn) scanBtn.onclick = async () => {
    try {
      const r = await api(`/api/tasks/${tid}/scan`, { method: "POST" });
      toast(r.added ? `✅ 新增 ${r.added} 张工作区图片` : "工作区无新图片");
      renderTask(tid);
    } catch (e) { alert("同步失败：" + (e.message || e)); }
  };

  const fileInput = q("#f-bottle");
  const pickBtn = q("#btn-bottle");
  if (pickBtn && fileInput) {
    pickBtn.onclick = () => fileInput.click();
    fileInput.onchange = async () => {
      const f = fileInput.files && fileInput.files[0];
      if (!f) return;
      const fd = new FormData();
      fd.append("file", f);
      fd.append("slot", "bottle");
      pickBtn.disabled = true; pickBtn.textContent = "上传中…";
      try {
        const r = await api(`/api/tasks/${tid}/upload`, { method: "POST", body: fd });
        toast(r && r.converted_from
          ? `✅ 酒主体图已上传（${r.converted_from.replace(".", "").toUpperCase()} 已自动转为 JPEG 入库）`
          : "✅ 酒主体图已上传到工作区");
        renderTask(tid);
      } catch (e) {
        alert("上传失败：" + (e.message || e));
        pickBtn.disabled = false; pickBtn.textContent = "⬆ 上传酒瓶图";
      }
    };
  }

  const saveBtn = q("#brief-save");
  if (saveBtn) saveBtn.onclick = async () => {
    saveBtn.disabled = true;
    // 留空即采用灰字建议值，避免「看到建议却存不进去」
    const S = sug || {};
    const val = (sel, key) => (q(sel).value.trim() || S[key] || "");
    const usedSug = !q("#f-main").value.trim() && !!S.main_title;
    try {
      const r = await api(`/api/tasks/${tid}/brief`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          main_title: val("#f-main", "main_title"),
          sub_title: val("#f-sub", "sub_title"),
          small_text: val("#f-small", "small_text"),
          flavor_words: val("#f-flavor", "flavor_words"),
        }),
      });
      toast("✅ 物料已保存（已写入工作区 brief.json）" + (usedSug ? "，标题文字取自文案建议值" : ""));
      if (r.warnings && r.warnings.length) alert("⚠️ " + r.warnings.join("\n"));
      promptPreview = r.prompt_preview;
      renderTask(tid);
    } catch (e) { alert("保存失败：" + (e.message || e)); saveBtn.disabled = false; }
  };

  const pvBtn = q("#brief-preview");
  if (pvBtn) pvBtn.onclick = () => openTextModal("生图提示词预览", promptPreview || "");

  // 从文案带入：把推导值填进表单（不覆盖已填内容），确认后点「保存物料」
  const pullBtn = q("#brief-pull");
  if (pullBtn) pullBtn.onclick = () => {
    if (!sug || !(sug.main_title || sug.sub_title || sug.small_text)) return alert("文案侧还没有可带入的内容");
    const fill = (sel, val) => { const el = q(sel); if (el && !el.value.trim() && val) el.value = val; };
    fill("#f-main", sug.main_title);
    fill("#f-sub", sug.sub_title);
    fill("#f-small", sug.small_text);
    fill("#f-flavor", sug.flavor_words);
    toast("✅ 已带入（未覆盖已填内容），确认后点「保存物料」");
  };

  const genBtn = q("#gen-run");
  if (genBtn) genBtn.onclick = async () => {
    if (genBtn.dataset.busy === "1") return;
    const mode = q("#gen-mode").value;
    const label = mode === "final" ? "终图" : "草稿";
    const cntEl = q("#gen-count");
    let count = parseInt(cntEl && cntEl.value, 10);
    if (!(count >= 1)) count = 1;
    if (count > 8) count = 8;
    if (cntEl) cntEl.value = count;
    GEN_COUNT[tid] = count;
    genBtn.dataset.busy = "1"; genBtn.disabled = true;
    setGenStatus(tid, `${label}任务已提交，正在生成 ${count} 张…`);
    let jobId;
    try {
      const res = await api(`/api/tasks/${tid}/generate`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode, count }),
      });
      jobId = res.job_id;
    } catch (e) {
      setGenStatus(tid, "触发失败：" + (e.message || e), true);
      genBtn.disabled = false; genBtn.dataset.busy = "0"; return;
    }
    await renderTask(tid, true);    // 立刻渲染占位符（服务端已登记 queued），并保留滚动位置
    watchGen(tid, jobId, mode, onDone, count);
  };
}

// ------- 生图任务：占位符 + 轮询（服务端状态驱动，切 tab / 刷新都不丢） -------
const GEN_WATCH = {};      // tid -> 正在轮询的 jobId
const GEN_COUNT = {};      // tid -> 上次填的张数（切 tab / 重渲染后保留）

function genCountOf(tid) { return GEN_COUNT[tid] || 1; }

function wireGenCount(tid) {
  const el = document.querySelector("#gen-count");
  if (el) el.onchange = () => {
    let n = parseInt(el.value, 10);
    if (!(n >= 1)) n = 1;
    if (n > 8) n = 8;
    el.value = n;
    GEN_COUNT[tid] = n;
  };
}
const GEN_TIMERS = {};     // tid -> 占位符计时器（不能共用一个：串任务）

function setGenStatus(tid, text, isErr) {
  if (tid !== undefined && tid !== null && !scForeground(tid)) return;   // 别写进别的任务页面
  const el = document.querySelector("#gen-status");
  if (!el) return;
  el.className = "sem-status" + (isErr ? " error" : "");
  el.textContent = text || "";
}

function genPlaceholderHTML(job) {
  if (!job) return "";
  const label = job.mode === "final" ? "终图" : "草稿";
  const total = job.total || 1;
  const done = job.done_count || 0;
  const retry = (job.attempt || 1) > 1
    ? `<div class="ph-retry">第 ${job.attempt} 次尝试</div>` : "";
  const multi = total > 1;
  const head = multi ? `${label}生成中 ${Math.min(done + 1, total)}/${total}` : `${label}生成中…`;
  const bar = multi
    ? `<div class="ph-bar"><i style="width:${Math.round(done / total * 100)}%"></i></div>` : "";
  return `<div class="img-item gen-ph" title="${label}生成中">
      <div class="ph-canvas">
        <div class="spinner"></div>
        <div class="ph-label">${head}</div>
        ${bar}
        <div class="ph-time"><span data-gen-elapsed>${job.elapsed || 0}</span>s${done ? ` · 已完成 ${done} 张` : ""}</div>
        ${retry}
      </div>
      <span class="img-name">
        <span class="note">正在出图（Zine 纸感留白模板）${multi ? `，共 ${total} 张` : ""}，产物写入工作区 renders/</span>
        <em class="rel">任务 ${esc(String(job.job_id || "").slice(0, 8))}</em>
      </span>
    </div>`;
}

function startGenTimer(tid) {
  if (GEN_TIMERS[tid]) clearInterval(GEN_TIMERS[tid]);
  if (!scForeground(tid)) return;                     // 不在前台：等切回来 resumeGen 再起
  const el = document.querySelector("[data-gen-elapsed]");
  if (!el) return;
  let n = parseInt(el.textContent, 10) || 0;
  GEN_TIMERS[tid] = setInterval(() => {
    if (!scForeground(tid)) return;                   // 切走了就别碰别人的 DOM
    const e = document.querySelector("[data-gen-elapsed]");
    if (!e) { clearInterval(GEN_TIMERS[tid]); delete GEN_TIMERS[tid]; return; }
    n += 1; e.textContent = n;
  }, 1000);
}

async function watchGen(tid, jobId, mode, onDone) {
  if (GEN_WATCH[tid] === jobId) return;      // 已在轮询，避免重复
  GEN_WATCH[tid] = jobId;
  const label = mode === "final" ? "终图" : "草稿";
  const seq0 = NAV_SEQ;
  const tick = async () => {
    let s;
    try { s = await api(`/api/generate/${jobId}`); }
    catch (e) {
      GEN_WATCH[tid] = null;
      bgSettle(tid, null, seq0);
      setGenStatus(tid, "查询失败：" + (e.message || e), true);
      return;
    }
    if (s.status === "done") {
      GEN_WATCH[tid] = null;
      const list = s.images || [];
      const n = list.length || 1;
      // 只落库 + 原地更新：不弹图片弹窗（会打断手上的操作），也不把页面顶回去
      toast(s.partial ? `⚠ 出图 ${n} 张，${s.message || "部分失败"}（已存入任务）`
                      : `✅ 已生成 ${n} 张，已存入任务封面素材`);
      if (s.material_id && onDone) onDone(s.material_id);
      bgSettle(tid, null, seq0);
      const tip = n > 1 ? `已出图 ${n} 张 · 最新 ${s.rel_path || ""}` : `已出图 · ${s.rel_path || ""}`;
      setGenStatus(tid, s.partial ? `${tip}（${s.message || "部分失败"}）` : tip, !!s.partial);
    } else if (s.status === "error") {
      GEN_WATCH[tid] = null;
      bgSettle(tid, null, seq0);
      setGenStatus(tid, "出错：" + (s.message || "未知") + (s.stderr ? "\n" + s.stderr : ""), true);
    } else {
      setTimeout(tick, 3000);
    }
  };
  tick();
}

// 页面重渲染/刷新后，接回在跑的任务：占位符已在网格里，这里补计时器与轮询
function resumeGen(tid, genJob) {
  if (!genJob) { if (GEN_TIMERS[tid]) { clearInterval(GEN_TIMERS[tid]); delete GEN_TIMERS[tid]; } return; }
  if (!scForeground(tid)) { watchGen(tid, genJob.job_id, genJob.mode, null); return; }
  startGenTimer(tid);
  const label = genJob.mode === "final" ? "终图" : "草稿";
  setGenStatus(tid, `${label}任务正在生成…（占位符在封面素材首位，产物写入工作区 renders/）`);
  watchGen(tid, genJob.job_id, genJob.mode, null);
}

function imgGridHTML(images, selImage, task, genJob) {
  const ph = genJob ? genPlaceholderHTML(genJob) : "";
  if (!images.length) {
    return ph || `<div class="no-cards">这一组还没有图片。</div>`;
  }
  const ws = (task && task.workspace) || "";
  return ph + images.map(i => {
    // 说明文字：路径型 note 只显示文件名；note 与 rel_path 相同时不重复显示
    const note = i.note || "";
    const rel = i.rel_path || wsRel(i.image_path, ws);
    const isPath = /[/\\]/.test(note);
    const label = isPath ? note.split(/[/\\]/).pop() : note;
    const relShown = (isPath && (rel === note || label === rel.split(/[/\\]/).pop())) ? "" : rel;
    const tip = label || rel;
    return `<button class="img-item ${i.id === selImage ? 'sel' : ''}" data-img="${i.id}"
      data-path="${esc(i.image_path || "")}" data-name="${esc(label || rel || "")}" title="${esc(tip)}">
      <img src="${esc(i.image_url)}" alt="${esc(tip)}" onclick="event.stopPropagation();openLightbox('${esc(i.image_url)}','${esc(tip)}','${esc(i.image_path || "")}')"><span class="img-name">${i.in_workspace ? '<b class="ws-dot" title="位于工作区内">●</b> ' : ''}<span class="note">${esc(label)}</span>${relShown ? `<em class="rel">${esc(relShown)}</em>` : ""}</span>
    </button>`;
  }).join("");
}

// ------- 封面素材：草稿版 / 正式版 / 物料图 -------
const VARIANTS = ["draft", "final", "asset"];
function variantOf(img) {
  const v = (img && img.variant) || "";
  return VARIANTS.indexOf(v) >= 0 ? v : "draft";      // 未分类按草稿处理
}
// groups：要展示哪几组、按什么顺序（不传＝三组全出：正式版 / 草稿版 / 物料图）
const MAT_GROUPS = {
  final: ["✅ 正式版", "出图定稿用；任务列表里展示的就是这一组"],
  draft: ["🎨 草稿版", "构图验证用；点一张即选中为封面预览"],
  asset: ["🍾 物料图", "上传的酒瓶 / 图标参考图，不参与选版"],
};
function coverMaterialsHTML(images, selImage, task, genJob, groups) {
  const by = { draft: [], final: [], asset: [] };
  images.forEach(i => by[variantOf(i)].push(i));
  const order = (groups && groups.length) ? groups : ["final", "draft", "asset"];
  if (!images.length) {
    return `<h2>封面素材</h2><div class="img-grid cols-6">${imgGridHTML([], selImage, task, genJob)}</div>`;
  }
  const jobMode = genJob ? (genJob.mode || "draft") : null;
  const block = (key) => {
    const meta = MAT_GROUPS[key];
    if (!meta) return "";
    const list = by[key] || [];
    if (!list.length && jobMode !== key) return "";
    return `<div class="mat-block">
      <h2>${meta[0]} <span class="mat-count">${list.length}</span></h2>
      <p class="mat-hint">${meta[1]}</p>
      <div class="img-grid cols-6">${imgGridHTML(list, selImage, task, jobMode === key ? genJob : null)}</div>
    </div>`;
  };
  return order.map(block).join("");
}

// ------- 段落拆分辅助 -------
const SEC_ORDER = [["title", "标题（钩子）"], ["story", "相关故事"], ["distillery", "酒厂故事"], ["params", "参数信息"], ["flavor", "风味描述"], ["summary", "总结"]];
function sectKey(note) {
  const m = String(note || "").match(/^section=([a-z]+):(\d+)$/);
  return m ? m[1] : null;
}
function secDataFrom(candsByKey) {
  return SEC_ORDER
    .filter(([k]) => (candsByKey[k] || []).length)
    .map(([k, label]) => ({ key: k, label, cands: candsByKey[k].map((c, i) => Object.assign({}, c, { _i: i + 1 })) }));
}
// ------- 统一风格卡（前端侧只做结构：段标补前缀 + 合并版跳 story）-------
// 完整的格式归一在服务端 normalize_house_style()；前端点「🩺 格式归一」调 /api/normalize
const HS_EMOJI = /[\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]|[\uD800-\uDBFF][\uDC00-\uDFFF]/;
const HS_EMOJI_G = /[\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]|[\uD800-\uDBFF][\uDC00-\uDFFF]/g;
const HS_LEAD = /^(?:[-–—•*·>]+\s*)+/;
const HS_MARK_WORDS = [[["闻香", "香气", "闻"], "闻香👃"], [["口感", "口味", "入口", "饮"], "口感🥃"], [["尾韵", "余韵", "尾"], "尾韵🙆"]];
function hsMarkerOf(line) {
  let s = String(line || "").replace(/^[\s\u3000]+/, "").replace(HS_LEAD, "");
  const lead = s.match(HS_EMOJI);
  const had = !!(lead && lead.index === 0);
  if (had) s = s.replace(HS_EMOJI_G, "").replace(/^[\s\u3000]+/, "");
  for (const [words, canon] of HS_MARK_WORDS) {
    for (const w of words) {
      if (!s.startsWith(w)) continue;
      let rest = s.slice(w.length);
      const rl = rest.match(HS_EMOJI);
      const restHad = had || !!(rl && rl.index === 0);
      rest = rest.replace(HS_EMOJI_G, "").replace(/^[\s\u3000]+/, "");
      // 「尾韵 & 整体：」这类标记词后带 1~2 个修饰字再跟冒号的写法，一并吃掉
      const tail = rest.match(/^[^：:\n]{0,8}[：:]/);
      let colon;
      if (tail) { colon = true; rest = rest.slice(tail[0].length).trim(); }
      else { colon = rest.startsWith(":") || rest.startsWith("："); rest = rest.replace(/^[:：]\s*/, "").trim(); }
      return (restHad || colon) && rest ? [canon, rest] : null;
    }
  }
  return null;
}
function hsPeel(line) {
  let s = String(line || "");
  let had = false;
  for (let i = 0; i < 4; i++) {
    s = s.replace(/^[\s\u3000]+/, "").replace(HS_LEAD, "");
    const m = s.match(HS_EMOJI);
    if (!m || m.index !== 0) break;
    had = true;
    s = s.replace(HS_EMOJI_G, "");
  }
  return { text: s.replace(/^[\s\u3000]+/, "").trim(), had };
}
function hsSplitInline(text) {
  // 老候选常把三件套挤在一行（闻香：…口感：…尾韵：…）→ 拆成三行再归一
  const out = [];
  String(text || "").split("\n").forEach(ln => {
    if (/^\s*[^\u4e00-\u9fff]*\s*(?:闻香|香气)\s*[:：👃]/.test(ln)) {
      const parts = ln.split(/\s*(?=(?:口感|口味|尾韵|余韵)[^：:\n]{0,6}\s*[:：])/).filter(p => p.trim());
      (parts.length > 1 ? parts : [ln]).forEach(p => out.push(p));
    } else out.push(ln);
  });
  return out.join("\n");
}
function houseFlavorLines(text) {
  const out = [];
  hsSplitInline(text).split("\n").forEach(ln => {
    if (!ln.trim()) return;
    const mk = hsMarkerOf(ln);
    if (mk) { out.push(mk[0] + " " + mk[1]); return; }
    const p = hsPeel(ln);
    if (p.text) out.push(p.text);
  });
  return out.join("\n");
}
function spliceCopy(secData, checked, images, selImage) {
  const isChk = id => checked.has(id);
  const titleG = secData.find(g => g.key === "title");
  const titleCands = titleG ? titleG.cands.filter(c => isChk(c.id)) : [];
  const tc = titleCands[titleCands.length - 1];   // 最后勾选的标题成为主标题（点击即切换）
  // 注意：标题候选的 title 字段存的是**小标签**（如「选择型钩子」），标题文本在 body 里
  const title = tc
    ? ((tc.body || "").split("\n")[0] || "").replace(/^\s*\d+\s*[).、]\s*/, "").trim() || (tc.title || "")
    : "";
  // distillery 选中「合并版」（小标签以「合并」起头）时，跳过 story 段，避免来路重复
  const distG = secData.find(g => g.key === "distillery");
  const merged = !!(distG && distG.cands.some(c => isChk(c.id) && String(c.title || "").trim().startsWith("合并")));
  const parts = [];
  secData.forEach(g => {
    if (g.key === "title") return;
    if (g.key === "story" && merged) return;
    g.cands.forEach(c => {
      if (!isChk(c.id) || !(c.body || "").trim()) return;
      const body = (c.body || "").trim();
      parts.push(g.key === "flavor" ? houseFlavorLines(body) : body);
    });
  });
  const body = parts.join("\n\n");
  const image = images.find(i => i.id === selImage) || null;
  return { copy: { id: null, title, body }, image, merged };
}
// ------- DETAIL dispatcher -------
function watchTaskActivity(tid) {
  if (window.__taskActivityPoll) { clearTimeout(window.__taskActivityPoll); window.__taskActivityPoll = null; }
  const tick = async () => {
    let d;
    try { d = await api(`/api/tasks/${tid}`); } catch (e) { return; }
    const a = d.activity;
    let box = app.querySelector("#task-activity");
    if (!box && a) { injectTaskActivity(tid, a); return; }     // 刚开跑：把横幅建出来并接着轮询
    if (!box) return;
    if (!a) {                       // 跑完 → 还看着这条就原地出结果；已走开则只提示，不切页面
      box.remove();
      const still = routeTaskId() === tid;
      if (window.__taskActivityRendered !== tid) {
        window.__taskActivityRendered = tid;
        bgSettle(tid, null, still ? NAV_SEQ : NAV_SEQ - 1);
      }
      return;
    }
    box.innerHTML = `${activityBadge(a)}<span class="review-note">正在跑，完成后这里自动出现内容（可以先去干别的，回来还在）。</span>`;
    window.__taskActivityPoll = setTimeout(tick, 5000);
  };
  tick();
}

async function renderTask(tid, keepScroll) {
  const keepY = keepScroll ? window.scrollY : 0;
  let d;
  try { d = await api(`/api/tasks/${tid}`); } catch (e) { app.innerHTML = `<div class="err">加载失败: ${esc(e.message)}</div>`; return; }
  // 异步等待期间用户可能已切到别的任务/列表：丢弃这次渲染，别把 A 的页面盖到 B 的路由上
  if (routeTaskId() !== tid) { return; }
  const { task, copies, images, saved } = d;
  task.product = d.product || null;
  const candsByKey = {}; let finalize = null; const whole = [];
  copies.forEach(c => {
    const k = sectKey(c.note);
    if (k) { (candsByKey[k] = candsByKey[k] || []).push(c); }
    else if ((c.note || "") === "定稿") { finalize = c; }
    else { whole.push(c); }
  });
  // 归档区排序：原文沉底；其余按归档时间倒序（最近被顶下来的在最上面），没时间的退化为 id 倒序
  whole.sort((a, b) => {
    const ar = (a.note === "原始品饮文案") ? 1 : 0;
    const br = (b.note === "原始品饮文案") ? 1 : 0;
    if (ar !== br) return ar - br;
    const aa = a.archived_at || "", ba = b.archived_at || "";
    if (!aa && ba) return 1;                     // 没有归档时间的沉底
    if (aa && !ba) return -1;
    if (aa !== ba) return ba.localeCompare(aa);  // 都有：最近归档的在前
    return (b.id || 0) - (a.id || 0);
  });
  const sectionMode = Object.keys(candsByKey).length > 0;
  // 进来（或阶段推进）就聚焦到该看的 tab：成品 → 文案创作 → 语音转写
  // 与 tabbar 完全同口径：有这个材料才有「🎙 语音转写」tab，别把焦点指到不存在的 tab
  const hasTranscript = whole.some(c => (c.note || "") === "转写来源");
  landTabFor(tid, { saved: !!(saved && saved.copy), sections: sectionMode, transcript: hasTranscript });
  const genJob = d.gen_job || null;
  task.locked_source = d.locked_source || null;     // 两个渲染函数都拿得到 task
  task.source_pick = d.source_pick || null;         // 原文取自录音稿 / 便签正文
  task.scene_covers = d.scene_covers || [];         // 实拍场景成品记录（成品 tab 里可直接换封面）
  task.final_check = d.final_check || null;         // 成品真实性校验（未校验 / 已校验 / 待确认）
  const genExtra = [d.brief, d.brief_status, d.prompt_preview, genJob, d.style, genCountOf(tid), d.tidy_job || null];
  const rendered = sectionMode
    ? await renderSectionTask(task, tid, secDataFrom(candsByKey), finalize, whole, images, saved, ...genExtra)
    : await renderWholeTask(task, tid, copies, images, saved, ...genExtra);
  if (keepScroll) requestAnimationFrame(() => window.scrollTo(0, keepY));
  injectTaskActivity(tid, d.activity);      // 任务在跑（转写/调研/分析/生图/审稿）时，页首挂一条进度
  injectResumeButton(tid, copies);          // 便签来源的任务：给「续跑」入口
  wireDetailDelete(tid, task.name || task.title);   // 详情页也能直接删
  wireFinalVerify(tid);                             // 成品 tab：校验文章真实性
  return rendered;
}

// 从便签链接来的任务：给一个「开始 / 续跑」按钮（批量导入先建空壳；服务重启打断后也能一键接着跑）
function injectResumeButton(tid, copies) {
  const src = (copies || []).find(c => (c.note || "") === "转写来源");
  if (!src) return;
  const broken = (document.querySelector(".task-name") || {}).textContent || "";
  const interrupted = broken.includes("转写中断");
  // 还没有转写原文 = 批量导入建的空壳，文案是「还没开始转写」
  const notStarted = !(copies || []).some(c => (c.note || "") === "原始品饮文案");
  const hint = interrupted ? "⚠️ 这次转写被服务重启打断了。"
    : notStarted ? "这条任务还没开始转写（批量导入时先只建了任务）。"
    : "这条任务的原文来自便签链接。";
  app.insertAdjacentHTML("afterbegin",
    `<div class="task-activity">
      <span class="review-note">${hint}
        链接：<code>${esc(src.body || "")}</code></span>
      <button class="btn mini" id="resume-intake">${notStarted ? "▶ 开始转写" : "↻ 续跑这条便签"}</button>
    </div>`);
  const btn = document.querySelector("#resume-intake");
  btn.onclick = async () => {
    const label = btn.textContent;
    btn.disabled = true; btn.textContent = "已提交，正在开跑…";
    try {
      const r = await api(`/api/tasks/${tid}/resume-intake`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ auto_analyze: "0", research: "1" }),   // 只转写，出稿等你手动点
      });
      toast(r.reused ? "这条便签已经在转了，接上现有进度" : "↻ 已重新开始转写，进度会显示在这里");
      window.__taskActivityRendered = null;
      watchTaskActivity(tid);        // 原地更新进度，不整页重建（重建会让页面跳）
    } catch (e) {
      alert("开始转写失败：" + (e.message || e));
      btn.disabled = false; btn.textContent = label;
    }
  };
}

function wireDetailDelete(tid, taskName) {
  const btn = app.querySelector(`[data-del="${tid}"]`);
  if (!btn) return;
  btn.onclick = async (e) => {
    e.stopPropagation();
    if (!confirm(`删除任务「${(taskName || "").slice(0, 40)}」？\n\n会连同它的所有正文、图片和整个工作区目录一起删掉，不能撤销。`)) return;
    btn.disabled = true; btn.textContent = "删除中…";
    try {
      const r = await api(`/api/tasks/${tid}`, { method: "DELETE" });
      toast(`🗑 已删除 ${r.deleted.content_id}（正文 ${r.deleted.copies} 条 · 图 ${r.deleted.images} 张）`);
      location.hash = "#/";
      renderHome();
    } catch (err) {
      alert("删除失败：" + (err.message || err));
      btn.disabled = false; btn.textContent = "🗑 删除这个任务";
    }
  };
}

function injectTaskActivity(tid, act) {
  const old = document.querySelector("#task-activity");
  if (!act) { if (old) old.remove(); return; }
  if (old) {                                    // 已有就原地换内容，不重建、不位移
    old.innerHTML = `${activityBadge(act)}<span class="review-note">正在跑，完成后这里自动出现内容（可以先去干别的，回来还在）。</span>`;
  } else {
    const pane = app.querySelector(".tab-pane");
    const html = `<div id="task-activity" class="task-activity">${activityBadge(act)}
      <span class="review-note">正在跑，完成后这里自动出现内容（可以先去干别的，回来还在）。</span></div>`;
    if (pane) pane.insertAdjacentHTML("beforebegin", html);   // 插在内容区前面，不顶到页首
    else app.insertAdjacentHTML("afterbegin", html);
  }
  watchTaskActivity(tid);
}

// ------- DETAIL (section mode): 文案创作 tab + 封面创作 tab -------
async function renderSectionTask(task, tid, secData, finalize, whole, images, saved, brief, briefStatus, promptPreview, genJob, styleInfo, genCount, tidyJob) {
  const st = viewState(tid);
  let selImage = (st.selImage && images.some(i => i.id === st.selImage))
    ? st.selImage
    : (saved && saved.image ? saved.image.id : (images[0] && images[0].id));
  st.selImage = selImage;

  const checked = new Set();
  // 勾选规则：
  //   · localStorage 有有效勾选 → 原样恢复；
  //   · 无记录（null）或旧 id 全失效（候选重生成）→ 按「最推荐」标注做默认勾选并写入 localStorage；
  //   · 显式空数组 [] → 尊重用户清空，不再自动勾。
  // 这不是「瞎勾第一条」，而是带推荐标注的默认勾选（见 pickRecommendedCand）。
  const stored = loadChecked(tid);
  if (Array.isArray(stored) && stored.length) {
    stored.forEach(id => { if (secData.some(g => g.cands.some(c => c.id === id))) checked.add(id); });
    if (checked.size === 0) applyRecommendedChecks(secData, checked);   // id 全失效 → 重套推荐
  } else if (stored === null) {
    applyRecommendedChecks(secData, checked);
  } // stored === [] → 保持空
  // distillery 段的「合并版 / 独立版」互斥：有合并版就只留它（推荐默认本就不勾 distillery）
  const distG0 = secData.find(g => g.key === "distillery");
  if (distG0) {
    const merges = distG0.cands.filter(c => checked.has(c.id) && String(c.title || "").trim().startsWith("合并"));
    if (merges.length) distG0.cands.forEach(c => { if (!String(c.title || "").trim().startsWith("合并")) checked.delete(c.id); });
  }
  saveChecked(tid, checked);            // 固定当前（含推荐默认 / 全空）状态，供切 tab / 刷新后恢复
  const isChk = id => checked.has(id);
  const copyTotal = secData.reduce((n, g) => n + g.cands.length, 0) + whole.length;
  const sug = await polishCoverText(deriveCoverText(task, secData.flatMap(g => g.cands), [...checked]), task);
  if (!st.copyView) st.copyView = finalize ? "final" : "splice";
  if (!finalize) st.copyView = "splice";
  const copyView = st.copyView;

  app.innerHTML = `
    <div class="crumb"><a href="#/">← 返回任务列表</a></div>
    <div class="page-title-row">
      <h1 class="page-title">${esc(task.name)} <span class="tag">WB ${esc(task.wb_id || "-")}</span> <span class="tag cid">${esc(task.content_id || "-")}</span></h1>
      <button class="btn mini danger" data-del="${tid}">🗑 删除这个任务</button>
    </div>
    ${tabbarHTML(st, copyTotal, images.length, briefStatus, !!(saved && saved.copy),
                 whole.some(c => (c.note || "") === "转写来源"), !!(tidyJob && tidyJob.job_id))}

    ${whole.some(c => (c.note || "") === "转写来源") ? transcriptPaneHTML(task, tid, whole, tidyJob) : ""}
    <div class="tab-pane ${st.tab === "copy" ? "active" : ""}" data-pane="copy">
      <div class="detail-layout">
        <div class="studio">
          <h2>正文素材（分段落 · 勾选可多选，未勾选不参与拼接）</h2>
          <div class="sec-picker">
            ${secData.map(g => `
              <div class="sec-group" data-group="${g.key}">
                <div class="sec-group-title">
                  <span class="sec-name">${esc(g.label)}${g.cands.some(c => isChk(c.id)) ? "" : '<span class="sec-none">未勾选</span>'}</span>
                  <span class="sec-tools">
                    <input class="sec-hint" data-hint-for="${g.key}"
                      placeholder="偏向（可选）：更口语 / 多写桶型 / 别提价格 …">
                    <button class="btn mini sec-regen" data-regen="${g.key}" title="只用本板块的规则重新生成候选（会替换现有候选）">🔄 重生成</button>
                  </span>
                </div>
                <div class="sem-status sec-regen-status" data-regen-status="${g.key}"></div>
                ${g.cands.map(c => {
                  const recId = recommendedCandId(g.key, g.cands);
                  const isRec = recId != null && c.id === recId;
                  return `<div class="copy-item cand ${isChk(c.id) ? 'sel' : ''} ${isRec ? 'cand-recommended' : ''}" data-cand="${c.id}">
                  <label class="cand-check"><input type="checkbox" data-check="${c.id}" ${isChk(c.id) ? 'checked' : ''}></label>
                  <div class="cand-main">
                    <div class="copy-row">
                      <div class="copy-title">候选 ${c._i}${c.title ? (" · " + esc(c.title)) : ""}${isRec ? '<span class="cand-rec-badge" title="最推荐路径默认勾选">推荐</span>' : ""}</div>
                      <button class="btn mini" onclick="event.stopPropagation();copyTextFromEl(this)" data-title="${esc(c.title || "")}" data-body="${esc(c.body || "")}">📋 复制</button>
                      <button class="btn mini edit-mat" data-edit-id="${c.id}" data-edit-title="${esc(c.title || "")}" data-edit-body="${esc(c.body || "")}">✎ 编辑</button>
                    </div>
                    <div class="cand-body">${esc(c.body || "")}</div>
                  </div>
                </div>`;
                }).join('')}
              </div>`).join('')}
          </div>
          ${whole.length ? `<h3 class="sub-h">历史文案 / 归档版本（旧模板 + 之前的正式版本 · 点行看全文，可编辑或选为正式版本）</h3><div class="copy-list">${whole.map(w => `
            <div class="copy-item hist-row" data-htitle="${esc(w.title || "（无标题）")}" data-hbody="${esc(w.body || "")}">
              <div class="copy-row"><div class="copy-title">${esc(w.title || "（无标题）")}</div><span class="hist-meta">${histMetaHTML(w)}</span><span class="hist-hint">👁 全文</span>${(saved && saved.copy && saved.copy.id === w.id)
                ? '<span class="hist-cur">当前正式版本</span>'
                : `<button class="btn mini hist-use" data-use-id="${w.id}" data-use-title="${esc(w.title || "（无标题）")}">✅ 选为正式版本</button>`}<button class="btn mini edit-mat" data-edit-id="${w.id}" data-edit-title="${esc(w.title || "")}" data-edit-body="${esc(w.body || "")}">✎ 编辑</button></div>
            </div>`).join('')}</div>` : ''}
        </div>

        <div class="preview">
          <div class="preview-head">
            <h2>文案预览</h2>
            <div class="seg">
              <button class="seg-btn ${copyView === "final" ? "on" : ""}" data-copyview="final" ${finalize ? "" : "disabled"}>正式版本</button>
              <button class="seg-btn ${copyView === "splice" ? "on" : ""}" data-copyview="splice">按勾选拼接</button>
            </div>
          </div>
          <div id="preview"></div>
          ${finalize ? `<div class="saved-status">当前正式版本：<b>${esc(finalize.title || "（无标题）")}</b> <button class="btn mini edit-mat" data-edit-id="${finalize.id}" data-edit-title="${esc(finalize.title || "")}" data-edit-body="${esc(finalize.body || "")}">✎ 编辑</button><span class="fz-note">「用勾选内容更新正式版本」＝把左边<em>勾选的素材拼接结果</em>变成正式版本，现在这一版自动退回下方「历史」（不会丢）。</span></div>` : '<div class="saved-status">还没有正式版本：勾选左侧素材后点下面的按钮，或直接点历史区某条的「选为正式版本」。</div>'}
          <div class="actions">
            <button id="save-version" class="btn primary">${finalize ? "📌 用勾选内容更新正式版本" : "📌 把勾选内容设为正式版本"}</button>
            ${finalize ? `<button id="clear-version" class="btn">清除版本</button>` : ''}
          </div>
          <div class="pull-block">
            <button id="pull-to-cover" class="btn">⬇ 带入封面物料</button><button id="pull-to-cover-force" class="btn mini" title="用当前选中的标题/参数覆盖封面文字字段（已填的也一起覆盖）">覆盖已填</button>
            <span class="pull-note">把<em>选中的标题</em>与<em>参数信息</em>写进封面创作的文字字段（只补空白，不覆盖已填）。</span>
          </div>
          <div class="sem-block">
            <button id="normalize-copy" class="btn">🩺 格式归一（统一风格卡）</button>
            <button id="style-check" class="btn">🔎 风格体检</button>
            <span class="review-note">格式归一是<em>纯代码</em>跑的确定性修正（段标 / 参数行 / 标点 / tags），不调模型、秒回；风格体检只报告不改。
              规则见 <code>HOUSE-STYLE-RULES.md</code>。</span>
            <div id="normalize-status" class="sem-status"></div>
          </div>
          <div class="sem-block">
            <button id="direct-splice" class="btn" title="不调模型：把勾选的素材按段落顺序直接拼成正文并落成正式版本（秒出）">📎 直接拼接出稿</button>
            <button id="semantic-splice" class="btn">✨ 语义拼接出稿</button>
            <div id="semantic-status" class="sem-status"></div>
          </div>
          <div class="review-block">
            <button id="copy-review" class="btn">🔍 文案检测（小红书发布前审）</button>
            <span class="review-note">调 <code>yuwen-publish-precheck</code> skill 审<em>当前显示</em>的这份文案：结论 / 问题清单 / 可直接替换的改法 / 发布前检查单。约 1–2 分钟。</span>
            <div id="review-status" class="sem-status"></div>
          </div>
          ${analyzeBlockHTML(true)}
        </div>
      </div>
    </div>


    ${scenePaneHTML(tid, st)}

    <div class="tab-pane ${st.tab === "final" ? "active" : ""}" data-pane="final">
      ${finaleHTML(task, saved, task.locked_source)}
    </div>
  `;

  const drawAll = () => {
    drawCopyPreview(secData, checked, images, selImage, finalize, st.copyView);
    if (app.querySelector('[data-pane="cover"]')) drawCoverPreview(images, selImage, saved, finalize);
  };
  wireScenePane(tid, task, st);
  drawAll();
  wireBrief(tid, task, promptPreview, (mid) => { st.selImage = mid; selImage = mid; }, sug);
  wireSectionRegen(tid, secData);
  wireTranscript(tid, whole, tidyJob);
  wireTabs(tid, st, (t) => {
    if (t === "final") loadPublishPanel(tid);
  });
  wireScenePane(tid, task, st);
  if (st.tab === "final") loadPublishPanel(tid);
  wireFinaleTags(tid, saved);
  resumeGen(tid, genJob);
  wireGenCount(tid);
  wireAnalyze(tid, true);

  // 文案创作 → 封面文字：只补空白，不覆盖用户已填内容
  const pullBtn = app.querySelector("#pull-to-cover");
  if (pullBtn) pullBtn.onclick = async () => {
    try {
      const n = await pullCoverText(tid, sug, brief, false);
      if (n) { toast(`✅ 已带入 ${n} 个字段到封面物料`); renderTask(tid); }
    } catch (e) { alert("带入失败：" + (e.message || e)); }
  };
  // 覆盖带入：字段已有旧值时也能盖掉（先确认，避免误覆盖）
  if (app.querySelector("#pull-to-cover-force")) app.querySelector("#pull-to-cover-force").onclick = async () => {
    const list = ["main_title", "sub_title", "small_text"]
      .map(k => `${k}：${((brief || {})[k] || "（空）")} → ${((sug || {})[k] || "（无建议）")}`).join("\n");
    if (!confirm(`用当前选中素材覆盖封面文字字段（已填的也会被覆盖）：\n\n${list}\n\n继续吗？`)) return;
    try {
      const n = await pullCoverText(tid, sug, brief, true);
      toast(n ? `✅ 已覆盖带入 ${n} 个字段` : "没有可带入的建议值");
      if (n) renderTask(tid);
    } catch (e) { alert("覆盖带入失败：" + (e.message || e)); }
  };

  // 文案预览：定稿 / 按勾选拼接 切换
  app.querySelectorAll("[data-copyview]").forEach(b => b.onclick = () => {
    if (b.disabled) return;
    st.copyView = b.dataset.copyview;
    app.querySelectorAll("[data-copyview]").forEach(x => x.classList.toggle("on", x.dataset.copyview === st.copyView));
    drawCopyPreview(secData, checked, images, selImage, finalize, st.copyView);
  });

  // 文案检测：审「当前显示」的那份（所见即所审）
  const revBtn = app.querySelector("#copy-review");
  const revStatus = app.querySelector("#review-status");
  if (revBtn) revBtn.onclick = async () => {
    if (revBtn.dataset.busy === "1") return;
    const shown = currentShownCopy(secData, checked, images, selImage, finalize, st.copyView);
    if (!shown.body.trim()) return alert("当前没有可检测的文案");
    revBtn.dataset.busy = "1"; revBtn.disabled = true;
    revStatus.className = "sem-status";
    revStatus.textContent = "正在审稿…（调 yuwen-publish-precheck skill，约 1–2 分钟）";
    let jobId;
    try {
      const res = await api(`/api/tasks/${tid}/review`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: shown.title, body: shown.body }),
      });
      jobId = res.job_id;
    } catch (e) {
      revStatus.className = "sem-status error";
      revStatus.textContent = "触发失败：" + (e.message || e);
      revBtn.disabled = false; revBtn.dataset.busy = "0"; return;
    }
    const poll = async () => {
      let s;
      try { s = await api(`/api/review/${jobId}`); }
      catch (e) {
        revStatus.className = "sem-status error";
        revStatus.textContent = "查询失败：" + (e.message || e);
        revBtn.disabled = false; revBtn.dataset.busy = "0"; return;
      }
      if (s.status === "done") {
        revBtn.disabled = false; revBtn.dataset.busy = "0";
        revStatus.className = "sem-status";
        revStatus.textContent = s.rel_path ? `报告已存档：${s.rel_path}` : "报告已完成（未存档）";
        openTextModal("文案检测报告（小红书 · 发布前审）", s.report || "");
      } else if (s.status === "error") {
        revStatus.className = "sem-status error";
        revStatus.textContent = "出错：" + (s.message || "未知") + (s.stderr ? "\n" + s.stderr : "");
        revBtn.disabled = false; revBtn.dataset.busy = "0";
      } else {
        setTimeout(poll, 3000);
      }
    };
    poll();
  };

  app.querySelectorAll("[data-check]").forEach(cb => {
    cb.onchange = () => {
      const id = +cb.dataset.check;
      if (cb.checked) checked.add(id); else checked.delete(id);
      // distillery 段内「合并版」与「独立版」互斥：合并版已含来路 + 硬事实，同选会重复
      const distG = secData.find(g => g.key === "distillery");
      if (distG && distG.cands.some(c => c.id === id)) {
        const cur = distG.cands.find(c => c.id === id);
        const isMerge = String(cur.title || "").trim().startsWith("合并");
        distG.cands.forEach(c => {
          if (c.id === id) return;
          const other = String(c.title || "").trim().startsWith("合并");
          if (cb.checked && other !== isMerge && checked.has(c.id)) {
            checked.delete(c.id);
            const box = app.querySelector(`[data-check="${c.id}"]`);
            if (box) { box.checked = false; const it = box.closest(".copy-item"); if (it) it.classList.remove("sel"); }
          }
        });
      }
      const item = cb.closest(".copy-item");
      if (item) item.classList.toggle("sel", cb.checked);
      saveChecked(tid, checked);
      drawCopyPreview(secData, checked, images, selImage, finalize, st.copyView);
    };
  });

  app.querySelectorAll("[data-edit-id]").forEach(btn => {
    btn.onclick = (e) => {
      e.stopPropagation();
      openEditModal(+btn.dataset.editId, btn.dataset.editTitle, btn.dataset.editBody, tid);
    };
  });

  app.querySelectorAll(".hist-row").forEach(row => {
    row.onclick = () => openTextModal(row.dataset.htitle, row.dataset.hbody);
  });

  // 历史文案 → 选为正式版本（这一版变成当前定稿，现定稿退回历史）
  app.querySelectorAll("[data-use-id]").forEach(btn => {
    btn.onclick = async (e) => {
      e.stopPropagation();
      const title = btn.dataset.useTitle || "（无标题）";
      if (!confirm(`把这一版选为正式版本？\n\n《${title}》\n\n当前正式版本会退回左侧「历史」，不会丢。`)) return;
      btn.disabled = true;
      let r;
      try {
        r = await api(`/api/tasks/${tid}/finalize/use`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ material_id: +btn.dataset.useId, image_id: selImage || null }),
        });
      } catch (err) {
        btn.disabled = false;
        return alert("设为正式版本失败：" + (err.message || err));
      }
      st.copyView = "final";
      toast((r.already ? "这一版本来就是正式版本" : (r.swapped ? "✅ 已选为正式版本（原定稿已退回历史）" : "✅ 已选为正式版本"))
        + (r.version_set ? "" : "（无封面，暂未成为发布版本）")
        + (r.title_synced ? "，主标题已同步" : ""));
      renderTask(tid);
    };
  });

  const wireImgPicks = () => {
    app.querySelectorAll(".img-item").forEach(b => b.onclick = () => {
      selImage = +b.dataset.img;
      st.selImage = selImage;
      app.querySelectorAll(".img-item").forEach(x => x.classList.toggle("sel", +x.dataset.img === selImage));
      drawCopyPreview(secData, checked, images, selImage, finalize, st.copyView);
      drawCoverPreview(images, selImage, saved, finalize);
    });
  };
  wireImgPicks();

  // 原地刷新器：后台任务（生图 / 场景）跑完时只更新对应区块，不整页重建
  TASK_REFRESH[tid] = {
    cover: async () => {
      if (routeTaskId() !== tid) return false;
      let d;
      try { d = await api(`/api/tasks/${tid}`); } catch (e) { return false; }
      if (routeTaskId() !== tid) return false;
      const box = app.querySelector("#cover-materials");
      if (!box) return false;
      const imgs = d.images || [];
      box.innerHTML = coverMaterialsHTML(imgs, st.selImage, d.task || task, d.gen_job || null);
      images.length = 0; imgs.forEach(x => images.push(x));      // 让闭包里的 images 跟上
      wireImgPicks();
      loadSceneMaterials(tid);                                    // 场景 tab 的素材库同步
      return true;
    },
    scene: () => {
      if (routeTaskId() !== tid) return false;
      loadSceneOptions(tid);
      loadSceneLibrary(tid).then(() => loadSceneHistory(tid));
      loadSceneMaterials(tid);
      resumeSceneJob(tid);
      return true;
    },
  };


  // 把「勾选拼接结果」设为正式版本：后端会先把旧定稿退回「历史」，不再原地覆盖
  const saveDraft = async () => {
    const { copy } = spliceCopy(secData, checked, images, selImage);
    if (!copy.body.trim()) return alert("当前按勾选拼不出正文，先勾选素材");
    let r;
    try {
      r = await api(`/api/tasks/${tid}/finalize/save`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: copy.title, body: copy.body, image_id: selImage || null }),
      });
    } catch (e) { return alert("设为正式版本失败：" + (e.message || e)); }
    st.copyView = "final";                 // 保存后切到「正式版本」，让更新可见
    const arch = r.archived_previous ? "（上一版已退回历史）" : "（内容未变）";
    toast((r.version_set ? "✅ 已设为正式版本" : "✅ 已存为正式版本文案（暂无封面，暂未成为发布版本）") + arch
      + (r.title_synced ? "，主标题已同步为正式版本标题" : ""));
    renderTask(tid);
  };

  app.querySelector("#save-version").onclick = saveDraft;
  const coverSave = app.querySelector("#cover-set-version");
  if (coverSave) coverSave.onclick = saveDraft;

  // 📎 直接拼接出稿：不调模型，把勾选素材按段落顺序拼好直接落成正式版本（秒回）
  const directBtn = app.querySelector("#direct-splice");
  if (directBtn) directBtn.onclick = async () => {
    if (directBtn.dataset.busy === "1") return;
    const { copy, merged } = spliceCopy(secData, checked, images, selImage);
    if (!copy.body.trim()) return alert("当前按勾选拼不出正文，先勾选素材");
    const n = checked.size;
    if (!confirm(`直接拼接出稿＝把勾选的 ${n} 条素材按段落顺序拼成正文，**不经过模型改写**（秒出）。\n\n`
      + (merged ? "注意：你勾选的酒厂段是「合并版」，相关故事段会被自动跳过。\n\n" : "")
      + `标题：${copy.title || "（无）"}\n正文约 ${copy.body.length} 字\n\n`
      + "会替换当前正式版本，旧版自动退回「历史」（不会丢）。继续吗？")) return;
    directBtn.dataset.busy = "1"; directBtn.disabled = true;
    semStatus.className = "sem-status";
    semStatus.textContent = "正在拼接并保存…";
    try {
      const r = await api(`/api/tasks/${tid}/finalize/save`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ title: copy.title, body: copy.body, image_id: selImage || null }),
      });
      st.copyView = "final";                     // 切到「正式版本」，让结果可见
      const iss = (r.style_issues || []).filter(i => i.level !== "info");
      const msg = `✅ 已直接拼接出稿：${r.title || "（无标题）"} · ${(r.body || "").length} 字`
        + (iss.length ? `\n体检 ${iss.length} 项待看：` + iss.map(i => i.msg).join("；") : " · 体检通过");
      toast("📎 直接拼接出稿已存为正式版本" + (r.archived_previous ? "（上一版已退回历史）" : ""));
      await renderTask(tid);                     // 重渲染后状态行会被重建，所以渲染完再写
      const st2 = document.querySelector("#semantic-status");
      if (st2) { st2.className = "sem-status" + (iss.length ? " error" : ""); st2.textContent = msg; }
    } catch (e) {
      semStatus.className = "sem-status error";
      semStatus.textContent = "直接拼接出稿失败：" + (e.message || e);
    }
    directBtn.dataset.busy = "0"; directBtn.disabled = false;
  };

  const clearBtn = app.querySelector("#clear-version");
  if (clearBtn) clearBtn.onclick = async () => {
    await api(`/api/tasks/${tid}/save`, { method: "DELETE" });
    toast("已清除版本"); renderTask(tid);
  };

  // ---- 🩺 格式归一（确定性、纯代码，不调模型） ----
  const normBtn = app.querySelector("#normalize-copy");
  const normStatus = app.querySelector("#normalize-status");
  if (normBtn) normBtn.onclick = async () => {
    if (normBtn.dataset.busy === "1") return;
    const cur = currentShownCopy(secData, checked, images, selImage, finalize, st.copyView);
    if (!cur.body) return alert("没有可归一的文案");
    normBtn.dataset.busy = "1"; normBtn.disabled = true;
    normStatus.textContent = "正在按统一风格卡归一…";
    try {
      const r = await api(`/api/normalize`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ task_id: tid, title: cur.title, body: cur.body })
      });
      const rep = r.report || {};
      const hit = Object.keys(rep).map(k => `${k}×${rep[k]}`).join("、");
      normStatus.textContent = "";
      const iss = (r.style_issues || []).map(i => `[${i.level}] ${i.msg}`).join("\n") || "✅ 6 项硬指标通过";
      openTextModal("🩺 格式归一" + (hit ? `（命中：${hit}）` : "（已符合风格卡）"),
        `规则：${r.doc}\n\n—— 体检 ——\n${iss}\n\n—— 归一后正文 ——\n${r.body || ""}`);
      if (confirm("归一完成（预览已弹出）。是否把归一后的版本存为正式版本？\n\n「确定」= 保存，旧版自动退回「历史」\n「取消」= 只预览，不保存")) {
        await api(`/api/tasks/${tid}/finalize/save`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ title: r.title, body: r.body, normalize: false })
        });
        toast("✅ 已把归一后的版本存为正式版本");
        renderTask(tid);
        return;
      }
    } catch (e) { normStatus.textContent = "归一失败：" + (e.message || e); }
    normBtn.disabled = false; normBtn.dataset.busy = "0";
  };

  // ---- 🔎 风格体检（只报不改） ----
  const checkBtn = app.querySelector("#style-check");
  if (checkBtn) checkBtn.onclick = async () => {
    if (checkBtn.dataset.busy === "1") return;
    checkBtn.dataset.busy = "1"; checkBtn.disabled = true;
    normStatus.textContent = "正在体检…";
    try {
      const r = await api(`/api/tasks/${tid}/style-check`);
      const iss = (r.issues || []).length
        ? (r.issues || []).map(i => `[${i.level}] ${i.msg}`).join("\n")
        : "✅ 通过：6 项硬指标全部达标";
      const secs = Object.keys(r.sections || {}).map(k => `${k}：${(r.sections[k] || []).join(" / ")}`).join("\n");
      normStatus.textContent = "";
      openTextModal(`🔎 风格体检 · ${r.content_id || ""}`,
        `规则：${r.doc}\n\n—— 问题 ——\n${iss}\n\n—— 各段候选小标签（同段文体必须一致）——\n${secs}`);
    } catch (e) { normStatus.textContent = "体检失败：" + (e.message || e); }
    checkBtn.disabled = false; checkBtn.dataset.busy = "0";
  };

  // ---- 语义拼接出稿（异步 headless agent + 轮询） ----
  const semBtn = app.querySelector("#semantic-splice");
  const semStatus = app.querySelector("#semantic-status");
  if (semBtn) semBtn.onclick = async () => {
    if (semBtn.dataset.busy === "1") return;
    if (!checked.size) return alert("请先勾选至少一个候选");
    semBtn.dataset.busy = "1"; semBtn.disabled = true;
    semStatus.textContent = "正在语义拼接出稿…（约 20~60 秒）";
    let jobId;
    try {
      const res = await api(`/api/finalize`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ task_id: tid, checked_ids: [...checked] }) });
      jobId = res.job_id;
    } catch (e) {
      semStatus.textContent = "触发失败：" + (e.message || e);
      semBtn.disabled = false; semBtn.dataset.busy = "0"; return;
    }
    const poll = async () => {
      let s;
      try { s = await api(`/api/finalize/${jobId}`); }
      catch (e) { semStatus.textContent = "查询失败：" + (e.message || e); semBtn.disabled = false; semBtn.dataset.busy = "0"; return; }
      if (s.status === "done") {
        semStatus.textContent = "";
        semBtn.disabled = false; semBtn.dataset.busy = "0";
        const arch = s.archived_previous ? "（上一版已退回历史）" : "";
        const stillHere = routeTaskId() === tid;
        if (stillHere) {                       // 还看着这条任务才弹全文；走开了就只提示，不打扰
          openTextModal(s.title || "语义出稿", s.body || "");
          if (s.fallback) {
            toast("⚠️ 语义拼接没拿到模型输出，已用「机械拼接」兜底");
            semStatus.textContent = s.fallback_reason || "";
          } else {
            toast((s.set_version ? "✅ 语义出稿已设为正式版本" : "✅ 语义出稿已存为正式版本文案（暂无封面，暂未成为发布版本）") + arch);
          }
          renderTask(tid);
        } else {
          toast(s.fallback ? "⚠️ 出稿完成（用了机械拼接兜底）· 在任务列表点开这条查看"
                           : "✅ 出稿完成" + arch + " · 在任务列表点开这条查看");
          refreshHomeActivity();
        }
      } else if (s.status === "error") {
        semStatus.textContent = "出错：" + (s.message || "未知")
          + (s.stderr ? "\n底层报错：" + String(s.stderr).slice(0, 240) : "")
          + (s.raw ? "\n模型原始输出：" + String(s.raw).slice(0, 240) : "");
        semBtn.disabled = false; semBtn.dataset.busy = "0";
      } else {
        setTimeout(poll, 2000);
      }
    };
    poll();
  };
}

// 文案预览卡：mode='final' 显示已存定稿，mode='splice' 显示按勾选的机械拼接
function drawCopyPreview(secData, checked, images, selImage, finalize, mode) {
  const el = document.getElementById("preview");
  if (!el) return;
  const { copy, image, merged } = spliceCopy(secData, checked, images, selImage);
  const useFinal = mode === "final" && !!finalize;
  const shown = useFinal ? { title: finalize.title || "", body: finalize.body || "" } : copy;
  const mergeNote = (!useFinal && merged) ? ' · <em class="merge-note">合并版已含来路，相关故事段自动跳过</em>' : "";
  const tag = useFinal
    ? '<span class="pv-tag">正式版本</span>'
    : `<span class="pv-tag alt">按勾选拼接${finalize ? "（未设为正式版本）" : ""}</span>${mergeNote}`;
  el.innerHTML = `<div class="card preview-card">
    <div class="card-img" ${image ? `onclick="openLightbox('${esc(image.image_url)}','','${esc(image.image_path || "")}')"` : ""}><img src="${image ? esc(image.image_url) : ""}" alt=""></div>
    <div class="card-body">
      <div class="title-row">
        <div class="card-title">${esc(shown.title || "（未定标题）")} ${tag}</div>
        <div class="title-actions">
          ${shown.body ? `<button class="btn mini" onclick="copyTextFromEl(this)" data-title="${esc(shown.title)}" data-body="${esc(shown.body)}">📋 文案</button>` : ""}
        </div>
      </div>
      <div class="card-text">${esc(shown.body || "（无内容）")}</div>
    </div>
  </div>`;
}

// 返回当前预览卡上显示的那份文案（给检测/带入用，做到所见即所审）
function currentShownCopy(secData, checked, images, selImage, finalize, mode) {
  if (mode === "final" && finalize) return { title: finalize.title || "", body: finalize.body || "" };
  const { copy } = spliceCopy(secData, checked, images, selImage);
  return { title: copy.title || "", body: copy.body || "" };
}

// 封面创作 tab 的右栏：当前选中封面的大图 + 归属信息
function drawCoverPreview(images, selImage, saved, finalize) {
  const el = document.getElementById("cover-preview");
  if (!el) return;
  const img = images.find(i => i.id === selImage);
  const isSaved = saved && saved.image && saved.image.id === selImage;
  el.innerHTML = img ? `
    <div class="card preview-card">
      <div class="card-img cover-big" onclick="openLightbox('${esc(img.image_url)}','${esc(img.note || "")}','${esc(img.image_path || "")}')"><img src="${esc(img.image_url)}" alt=""></div>
      <div class="card-body">
        <div class="cover-name">${esc(img.note || "")}</div>
        <div class="cover-rel"><code>${esc(img.rel_path || img.image_path || "")}</code></div>
        <div class="cover-flags">
          ${img.in_workspace ? '<span class="ok-badge">● 工作区内</span>' : '<span class="warn-badge">工作区外</span>'}
          ${isSaved ? '<span class="ok-badge">当前版本封面</span>' : ''}
        </div>
        <div class="title-actions">
          <button class="btn mini" onclick="copyImageFromEl(this)" data-url="${esc(img.image_url)}">🖼 复制图片</button>
        </div>
      </div>
    </div>` : `<div class="no-cards">还没有封面素材。左侧填写物料并点「生成封面」，或上传酒瓶图后生成。</div>`;

  const stateEl = document.getElementById("cover-save-state");
  if (stateEl) {
    stateEl.innerHTML = isSaved
      ? '这张已是<em>当前版本封面</em>。'
      : (img
        ? `点「用此封面 + 勾选文案设为正式版本」把这张和正式版本文案一起生效${finalize ? "" : "（还没正式版本文案时，先按勾选拼接）"}。`
        : '尚未选择封面。');
  }
}

// ------- DETAIL (whole mode / legacy): 同样拆两个 tab -------
async function renderWholeTask(task, tid, copies, images, saved, brief, briefStatus, promptPreview, genJob, styleInfo, genCount, tidyJob) {
  const st = viewState(tid);
  let selCopy = saved && saved.copy ? saved.copy.id : (copies[0] && copies[0].id);
  let selImage = (st.selImage && images.some(i => i.id === st.selImage))
    ? st.selImage
    : (saved && saved.image ? saved.image.id : (images[0] && images[0].id));
  st.selImage = selImage;
  let sug = await polishCoverText(deriveCoverText(task, copies, [], copies.find(c => c.id === selCopy)), task);

  app.innerHTML = `
    <div class="crumb"><a href="#/">← 返回任务列表</a></div>
    <div class="page-title-row">
      <h1 class="page-title">${esc(task.name)} <span class="tag">WB ${esc(task.wb_id || "-")}</span> <span class="tag cid">${esc(task.content_id || "-")}</span></h1>
      <button class="btn mini danger" data-del="${tid}">🗑 删除这个任务</button>
    </div>
    ${tabbarHTML(st, copies.length, images.length, briefStatus, !!(saved && saved.copy),
                 copies.some(c => (c.note || "") === "转写来源"), !!(tidyJob && tidyJob.job_id))}

    ${copies.some(c => (c.note || "") === "转写来源") ? transcriptPaneHTML(task, tid, copies, tidyJob) : ""}
    <div class="tab-pane ${st.tab === "copy" ? "active" : ""}" data-pane="copy">
      <div class="detail-layout">
        <div class="studio">
          <h2>正文素材（点选搭配）</h2>
          <div class="copy-list">${copies.map(c => `<div class="copy-item ${c.id === selCopy ? 'sel' : ''}" data-copy="${c.id}">
              <div class="copy-row">
                <div class="copy-title" data-title="${c.id}" data-titleval="${esc(c.title || "（无标题）")}">${esc(c.title || "（无标题）")}<span class="edit-hint"> ✎</span></div>
                <input class="copy-title-input" data-title-input="${c.id}" hidden>
                <button class="btn mini copy-toggle" data-toggle="${c.id}">展开全文</button>
              </div>
              <div class="copy-prev" data-prev="${c.id}">${esc((c.body || "").slice(0, 90))}</div>
              <div class="copy-full" data-full="${c.id}" hidden>
                <div class="copy-body-read" data-read="${c.id}">${esc(c.body)}</div>
                <textarea class="copy-edit-box" data-box="${c.id}" hidden>${esc(c.body)}</textarea>
                <div class="copy-edit-actions">
                  <button class="btn mini copy-edit" data-edit="${c.id}">编辑</button>
                  <button class="btn mini copy-edit-save" data-save="${c.id}" hidden>保存修改</button>
                  <button class="btn mini copy-edit-cancel" data-cancel="${c.id}" hidden>取消</button>
                </div>
              </div>
            </div>`).join("")}</div>
        </div>

        <div class="preview">
          <h2>预览组合</h2>
          <div id="preview"></div>
          <div class="saved-status">${saved ? `已保存版本：<b>${esc(saved.copy.title || "")}</b>` : '尚未保存版本'}</div>
          <div class="actions">
            <button id="save-version" class="btn primary">${saved ? "更新为当前版本" : "保存为当前版本"}</button>
            <button id="clear-version" class="btn" ${saved ? "" : "disabled"}>清除版本</button>
          </div>
          <div class="pull-block">
            <button id="pull-to-cover" class="btn">⬇ 带入封面物料</button><button id="pull-to-cover-force" class="btn mini" title="用当前选中的标题/参数覆盖封面文字字段（已填的也一起覆盖）">覆盖已填</button>
            <span class="pull-note">把<em>当前选中的正文标题</em>与正文里的参数行写进封面文字字段（只补空白，不覆盖已填）。</span>
          </div>
          ${analyzeBlockHTML(false)}
        </div>
      </div>
    </div>


    ${scenePaneHTML(tid, st)}

    <div class="tab-pane ${st.tab === "final" ? "active" : ""}" data-pane="final">
      ${finaleHTML(task, saved, task.locked_source)}
    </div>
  `;

  const drawAll = () => {
    drawPreview(copies.find(c => c.id === selCopy) || copies[0], images.find(i => i.id === selImage) || images[0]);
    if (app.querySelector('[data-pane="cover"]')) drawCoverPreview(images, selImage, saved, null);
  };
  drawAll();
  wireBrief(tid, task, promptPreview, (mid) => { st.selImage = mid; selImage = mid; }, sug);
  wireTranscript(tid, copies, tidyJob);
  wireTabs(tid, st, (t) => {
    if (t === "final") loadPublishPanel(tid);
  });
  if (st.tab === "final") loadPublishPanel(tid);
  wireFinaleTags(tid, saved);
  resumeGen(tid, genJob);
  wireGenCount(tid);
  wireAnalyze(tid, false);

  const pullBtn = app.querySelector("#pull-to-cover");
  if (pullBtn) pullBtn.onclick = async () => {
    try {
      sug = await polishCoverText(deriveCoverText(task, copies, [], copies.find(c => c.id === selCopy)), task);
      const n = await pullCoverText(tid, sug, brief, false);
      if (n) { toast(`✅ 已带入 ${n} 个字段到封面物料`); renderTask(tid); }
    } catch (e) { alert("带入失败：" + (e.message || e)); }
  };
  if (app.querySelector("#pull-to-cover-force")) app.querySelector("#pull-to-cover-force").onclick = async () => {
    const list = ["main_title", "sub_title", "small_text"]
      .map(k => `${k}：${((brief || {})[k] || "（空）")} → ${((sug || {})[k] || "（无建议）")}`).join("\n");
    if (!confirm(`用当前选中素材覆盖封面文字字段（已填的也会被覆盖）：\n\n${list}\n\n继续吗？`)) return;
    try {
      const n = await pullCoverText(tid, sug, brief, true);
      toast(n ? `✅ 已覆盖带入 ${n} 个字段` : "没有可带入的建议值");
      if (n) renderTask(tid);
    } catch (e) { alert("覆盖带入失败：" + (e.message || e)); }
  };

  app.querySelectorAll(".copy-item").forEach(item => {
    const id = +item.dataset.copy;
    item.onclick = () => {
      selCopy = id;
      app.querySelectorAll(".copy-item").forEach(x => x.classList.toggle("sel", +x.dataset.copy === selCopy));
      drawPreview(copies.find(c => c.id === selCopy), images.find(i => i.id === selImage));
    };
    const titleEl = item.querySelector("[data-title]");
    const titleInput = item.querySelector("[data-title-input]");
    titleEl.onclick = (e) => {
      e.stopPropagation();
      titleInput.value = titleEl.dataset.titleval;
      titleEl.hidden = true; titleInput.hidden = false; titleInput.focus();
    };
    titleInput.onblur = async () => {
      if (titleInput.dataset.cancel === "1") { titleInput.dataset.cancel = "0"; titleInput.hidden = true; titleEl.hidden = false; return; }
      const v = titleInput.value.trim();
      if (!v) { titleInput.hidden = true; titleEl.hidden = false; return; }
      await api(`/api/materials/${id}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ title: v }) });
      toast("✅ 标题已保存"); renderTask(tid);
    };
    titleInput.onkeydown = (e) => {
      if (e.key === "Enter") { e.preventDefault(); titleInput.blur(); }
      else if (e.key === "Escape") { titleInput.dataset.cancel = "1"; titleInput.hidden = true; titleEl.hidden = false; }
    };
    item.querySelector("[data-toggle]").onclick = (e) => {
      e.stopPropagation();
      const f = item.querySelector("[data-full]"), pr = item.querySelector("[data-prev]"), b = item.querySelector("[data-toggle]");
      const wasOpen = !f.hidden;
      app.querySelectorAll(".copy-item").forEach(x => {
        const xf = x.querySelector("[data-full]"), xp = x.querySelector("[data-prev]"), xt = x.querySelector("[data-toggle]");
        xf.hidden = true; if (xp) xp.hidden = false; if (xt) xt.textContent = "展开全文"; x.classList.remove("open");
        const rd = x.querySelector("[data-read]"), bx = x.querySelector("[data-box]");
        if (rd) rd.hidden = false; if (bx) bx.hidden = true;
        const ed = x.querySelector("[data-edit]"), sv = x.querySelector("[data-save]"), cn = x.querySelector("[data-cancel]");
        if (ed) ed.hidden = false; if (sv) sv.hidden = true; if (cn) cn.hidden = true;
      });
      if (!wasOpen) { f.hidden = false; if (pr) pr.hidden = true; b.textContent = "收起"; item.classList.add("open"); }
    };
    item.querySelector("[data-edit]").onclick = (e) => {
      e.stopPropagation();
      item.querySelector("[data-read]").hidden = true;
      item.querySelector("[data-box]").hidden = false;
      item.querySelector("[data-edit]").hidden = true;
      item.querySelector("[data-save]").hidden = false;
      item.querySelector("[data-cancel]").hidden = false;
    };
    item.querySelector("[data-save]").onclick = async (e) => {
      e.stopPropagation();
      const box = item.querySelector("[data-box]");
      await api(`/api/materials/${id}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ body: box.value }) });
      toast("✅ 正文已保存");
      renderTask(tid);
    };
    item.querySelector("[data-cancel]").onclick = (e) => {
      e.stopPropagation();
      item.querySelector("[data-read]").hidden = false;
      item.querySelector("[data-box]").hidden = true;
      item.querySelector("[data-edit]").hidden = false;
      item.querySelector("[data-save]").hidden = true;
      item.querySelector("[data-cancel]").hidden = true;
    };
  });

  app.querySelectorAll(".img-item").forEach(b => b.onclick = () => {
    selImage = +b.dataset.img;
    st.selImage = selImage;
    app.querySelectorAll(".img-item").forEach(x => x.classList.toggle("sel", +x.dataset.img === selImage));
    drawPreview(copies.find(c => c.id === selCopy), images.find(i => i.id === selImage));
    drawCoverPreview(images, selImage, saved, null);
  });

  const saveDraft = async () => {
    if (!selCopy || !selImage) return alert("请先选一个正文和一个封面");
    await api(`/api/tasks/${tid}/save`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ copy_id: selCopy, image_id: selImage }) });
    toast("✅ 版本已保存"); renderTask(tid);
  };
  app.querySelector("#save-version").onclick = saveDraft;
  const coverSave = app.querySelector("#cover-set-version");
  if (coverSave) coverSave.onclick = saveDraft;
  app.querySelector("#clear-version").onclick = async () => {
    await api(`/api/tasks/${tid}/save`, { method: "DELETE" });
    toast("已清除版本"); renderTask(tid);
  };
}


// ------- 封面创作（实拍场景）：酒款＋风味物质一次生成 → 酒标取色 → 锁定排版叠字 -------
const SCENE_STATE = {};        // tid -> { jobId, cover, mid, stage }
// 只保留「酒款＋风味物质一次生成」一种模式：场景类型与机位写死，
// 其余构图参数（主体大小、留白、种子、布景性格）由模板 scenes/cream-stone-unified.json 的提示词约束。
const SCENE_KIND = "cream-stone-unified";
const SCENE_CAMERA = "wallL";
let SCENE_MODE = "draft";      // 保留给旧调用；ImgAPI 模板按 imgapi_resolution 固定 1K

function scMode() { return SCENE_MODE === "final" ? "final" : "draft"; }

// 生成中的占位符：s.pending[plate|text|flavor|cover] = 说明文字
function scPending(tid, layer, label) {
  const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  s.pending = s.pending || {};
  if (label) s.pending[layer] = label; else delete s.pending[layer];
}

function scPlaceholderCell(label) {
  return `<div class="img-cell ph-cell" title="${esc(label)}">
      <div class="ph-thumb"><span class="ph-spin"></span></div>
      <span class="img-name"><span class="note">${esc(label)}</span></span>
    </div>`;
}

const SCENE_TIMERS = {};       // tid -> setInterval

function scenePaneHTML(tid, st) {
  const s = SCENE_STATE[tid] || {};
  return `<div class="tab-pane ${st.tab === "scene" ? "active" : ""}" data-pane="scene">
    <div class="detail-layout">
      <div class="studio">
        <div class="sc-head">
          <h2>实拍场景封面 · 酒款＋风味物质一次生成</h2>
          <button id="sc-go" class="btn primary">🎬 生成实拍场景封面</button>
        </div>
        <div class="scene-form">
          <label class="sc-row"><span>主色调</span>
            <select id="sc-tone"></select>
          </label>
        </div>
        <div id="sc-ref-box" class="scene-ref"></div>
        <div id="sc-status" class="saved-status">${s.stage ? esc(s.stage) : ""}</div>
        <div id="sc-content" class="scene-content"></div>
      </div>
      <div class="preview">
        <h2>封面预览</h2>
        <div id="sc-stage" class="sc-stage hidden">
          <img id="sc-bg" class="sc-layer sc-bg" alt="延展底">
          <img id="sc-plate" class="sc-layer" alt="底图">
          <img id="sc-flavor" class="sc-layer sc-flavor" alt="风味表达">
          <img id="sc-text" class="sc-layer" alt="文字层">
          <img id="sc-guide" class="sc-layer sc-guide hidden" alt="参考线">
          <div id="sc-guide-frame" class="sc-guide-frame hidden"></div>
        </div>
        <div id="sc-preview">${s.cover ? `<img class="sc-img" src="/api/image/${s.mid}">` : ""}</div>
        <div id="sc-report" class="saved-status"></div>
        <div id="sc-adjust" class="sc-adjust hidden">
          <div class="sc-adj-cols">
            <div class="sc-adj-col">
              <div class="sc-adj-title">整景平移微调 <span class="dim">（只动底图，文字层不动；也可在预览图上拖动定位）</span></div>
              <label class="sc-row"><span>左右</span><input id="sc-dx" type="range" min="-100" max="100" step="1" value="0"><b id="sc-dx-v">0</b></label>
              <label class="sc-row"><span>上下</span><input id="sc-dy" type="range" min="-100" max="100" step="1" value="0"><b id="sc-dy-v">0</b></label>
              <label class="sc-row"><span>底图缩放</span><input id="sc-plate-zoom" type="range" min="60" max="140" step="1" value="100"><b id="sc-plate-zoom-v">1.00×</b></label>
              <div class="hidden" id="sc-flavor-block">
              <div class="sc-adj-sep">风味表达层 <span class="dim">（写实原料团：渲染在文字下方）</span></div>
              <label class="sc-row"><span>左右</span><input id="sc-fdx" type="range" min="-25" max="25" step="1" value="0"><b id="sc-fdx-v">0</b></label>
              <label class="sc-row"><span>上下</span><input id="sc-fdy" type="range" min="-25" max="25" step="1" value="0"><b id="sc-fdy-v">0</b></label>
              <label class="sc-row"><span>风味缩放</span><input id="sc-fzoom" type="range" min="40" max="200" step="1" value="100"><b id="sc-fzoom-v">1.00×</b></label>
              <label class="sc-row" id="sc-fsquash-row" title="按台面倾角把碟子压扁/拉圆：<1 更扁（俯角更大），1.00＝不压"><span>台面透视</span><input id="sc-fsquash" type="range" min="35" max="160" step="1" value="100"><b id="sc-fsquash-v">1.00×</b></label>
              <div id="sc-fsquash-note" class="sc-note dim"></div>
              </div>
            </div>
            <div class="sc-adj-col sc-adj-col-text">
              <div class="sc-adj-title">文字层 <span class="dim">（默认对齐红框左上，只调大小）</span></div>
              <input id="sc-tdx" type="hidden" min="-25" max="25" step="0.1" value="0">
              <input id="sc-tdy" type="hidden" min="-25" max="25" step="0.1" value="0">
              <label class="sc-row"><span>文字缩放</span><input id="sc-tzoom" type="range" min="50" max="180" step="1" value="100"><b id="sc-tzoom-v">1.00×</b></label>
              <label class="sc-row"><span>参考线</span><input id="sc-guide-toggle" type="checkbox" checked></label>
            </div>
          </div>
          <div class="actions">
            <button id="sc-apply" class="btn primary">✅ 拼接出最终图</button>
            <button id="sc-reset" class="btn">↺ 复位</button>
          </div>
          <div id="sc-adj-log" class="saved-status"></div>
        </div>
        <div class="actions">
          <button id="sc-use" class="btn primary" ${s.mid ? "" : "disabled"}>📌 设为正式封面</button>
        </div>
      </div>
    </div>
    <div class="sc-layers-card">
      <div id="sc-history"></div>
      <div id="sc-materials"></div>
    </div>
  </div>`;
}

// 酒主体图：与「封面创作 · 生图物料输入」同源同交互
// （同一个 brief.bottle_image、同一条上传接口、同一个商品库按钮、同一段提示文案），
// 这里额外标出它就是提交给 ImgAPI 的那张参考图。
function renderSceneRefBox(o, tid) {
  const box = app.querySelector("#sc-ref-box");
  if (!box) return;
  const task = (SCENE_STATE[tid] || {}).task || {};
  const has = !!(o && o.has_bottle);
  // 已关联商品库时，主图可一键拿来当酒主体图（服务端负责复制进工作区）——
  // 与 briefBlockHTML 完全相同的取法与按钮，全局 .prod-bottle 委托会自动接管。
  const prodImg = (((task.product || {}).images) || []).find(i => i.key === "main");
  const prodMain = prodImg ? Object.assign({ pid: task.product.id }, prodImg) : null;
  const kb = o && o.bottle_size ? (o.bottle_size / 1024).toFixed(0) + " KB" : "";
  const locked = (SCENE_STATE[tid] || {}).locked || null;
  box.innerHTML = `
    ${locked ? `<div class="sc-locked">
      <span class="sc-locked-tag">📌 已锁定来源</span>
      <code title="${esc(locked.path)}">${esc(baseNameOf(locked.path))}</code>
      <button class="btn mini" id="sc-lock-copy" title="复制文件名（${esc(baseNameOf(locked.path))}）">📋 复制文件名</button>
      <button class="btn mini" id="sc-lock-clear" title="取消锁定（不影响已生成的封面）">解锁</button>
    </div>` : ""}
    <div class="brief-field">
      <label>酒主体图<span class="req">*</span></label>
      <div class="bottle-row">
        <div class="bottle-thumb">${has && o.bottle_url
          ? `<img id="sc-ref-img" src="${esc(o.bottle_url)}" alt="">`
          : (has ? '<span class="ph">无预览</span>' : '<span class="ph">未上传</span>')}</div>
        <div class="bottle-side">
          <input type="file" id="sc-f-bottle" accept="image/*" hidden>
          <div class="bottle-actions">
            <button class="btn mini" id="sc-btn-bottle">⬆ 上传酒瓶图</button>
            ${prodMain ? `<button class="btn mini prod-bottle" data-tid="${task.id}" data-pid="${prodMain.pid}" data-key="main" data-lock="1"
              title="把商品库的${esc(prodMain.label)}（${esc(prodMain.file)}）复制进工作区当参考图，并锁定为这条封面的来源">📌 锁定商品库主图</button>` : ""}
          </div>
        </div>
      </div>
    </div>`;
  const lockCopy = box.querySelector("#sc-lock-copy");
  if (lockCopy) lockCopy.onclick = async () => {
    const name = baseNameOf(locked.path);
    try { await navigator.clipboard.writeText(name); toast("📋 已复制文件名：" + name); }
    catch (e) { toast("复制失败：" + (e.message || e)); }
  };
  const lockClear = box.querySelector("#sc-lock-clear");
  if (lockClear) lockClear.onclick = async () => {
    try {
      await api(`/api/tasks/${tid}/scene/lock-source`, { method: "DELETE" });
      toast("已解锁来源");
      renderTask(tid, true);
    } catch (e) { toast("解锁失败：" + (e.message || e)); }
  };

  // 上传：与「封面创作」同一条接口、同一段提示文案
  const fileInput = box.querySelector("#sc-f-bottle");
  const pickBtn = box.querySelector("#sc-btn-bottle");
  if (pickBtn && fileInput) {
    pickBtn.onclick = () => fileInput.click();
    fileInput.onchange = async () => {
      const f = fileInput.files && fileInput.files[0];
      if (!f) return;
      const fd = new FormData();
      fd.append("file", f);
      fd.append("slot", "bottle");
      pickBtn.disabled = true; pickBtn.textContent = "上传中…";
      try {
        const r = await api(`/api/tasks/${tid}/upload`, { method: "POST", body: fd });
        toast(r && r.converted_from
          ? `✅ 酒主体图已上传（${r.converted_from.replace(".", "").toUpperCase()} 已自动转为 JPEG 入库）`
          : "✅ 酒主体图已上传到工作区");
        renderTask(tid);
      } catch (e) {
        alert("上传失败：" + (e.message || e));
        pickBtn.disabled = false; pickBtn.textContent = "⬆ 上传酒瓶图";
      }
    };
  }
  const img = box.querySelector("#sc-ref-img");
  const dim = box.querySelector("#sc-ref-dim");
  if (img && dim) {
    const show = () => { dim.textContent = img.naturalWidth ? img.naturalWidth + "×" + img.naturalHeight : "尺寸未知"; };
    if (img.complete) show(); else img.onload = show;
  }
}

async function loadSceneOptions(tid) {
  const box = app.querySelector("#sc-content");
  if (!box) return;
  try {
    const [o, bd] = await Promise.all([
      api(`/api/tasks/${tid}/scene/options`),
      api(`/api/tasks/${tid}/brief`).catch(() => ({ brief: {} })),
    ]);
    const b = bd.brief || {};
    const c = o.content || {};
    const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
    s.task = s.task || {};
    if (box.dataset.editing === "1") return;            // 正在编辑就别覆盖用户输入
    // 主色调：选项来自模板（scenes/cream-stone-unified.json 的 tones），界面不写死
    const tsel = app.querySelector("#sc-tone");
    if (tsel) {
      const tones = o.tones || [];
      const want = s.tone || o.default_tone || "white";
      tsel.innerHTML = tones.map(x => `<option value="${esc(x.key)}">${esc(x.name)}</option>`).join("");
      tsel.value = tones.some(x => x.key === want) ? want : (o.default_tone || "white");
      s.tone = tsel.value;
      tsel.onchange = () => {
        s.tone = tsel.value;
        const nm = (tsel.selectedOptions && tsel.selectedOptions[0] || {}).textContent || s.tone;
        toast("🎨 主色调：" + nm);
      };
    }
    s.brief = b;                                      // 供「已锁定来源」条渲染
    s.locked = o.locked_source || null;
    renderSceneRefBox(o, tid);                         // 酒主体图（= ImgAPI 的 urls 参考图）
    box.innerHTML = `
      <div class="sc-fields">
        <label class="sc-row"><span>主标题</span><textarea id="scf-main" rows="2" placeholder="例：奶油甜酒 · 拉弗格2022岛节">${esc(b.main_title || (c.title_lines || []).join(" / "))}</textarea></label>
        <label class="sc-row"><span>副标题</span><textarea id="scf-sub" rows="2" placeholder="例：拉弗格 2022 岛节 Cairdeas｜官方装瓶">${esc(b.sub_title || (c.subtitle || []).join("｜"))}</textarea></label>
        <label class="sc-row"><span>小字参数</span><textarea id="scf-small" rows="2" placeholder="例：Bourbon Cask, Ruby Port /n Wine Cask｜52.0%vol">${esc(b.small_text || c.small || "")}</textarea></label>
        <label class="sc-row"><span>风味词</span><input id="scf-flavor" value="${esc(b.flavor_words || (c.flavors || []).join("、"))}" placeholder="例：砂糖、香草、奶油、烟熏、蜂蜜（顿号分隔，最多 5 个）"></label>
        <div class="actions" style="margin:4px 0 0">
          <button id="scf-save" class="btn mini">💾 保存字段</button>
          <button id="sc-redo-text" class="btn mini" title="按上面「内容字段」重排文字层：底图不动">🔤 重新生成文字层</button>
          <span id="scf-status" class="saved-status"></span>
        </div>
      </div>`;
    box.querySelectorAll("#scf-main,#scf-sub,#scf-small,#scf-flavor").forEach(inp => {
      inp.addEventListener("focus", () => { box.dataset.editing = "1"; });
      inp.addEventListener("blur", () => { setTimeout(() => { box.dataset.editing = "0"; }, 200); });
    });
    const save = box.querySelector("#scf-save");
    if (save) save.onclick = async () => {
      const st = box.querySelector("#scf-status");
      st.textContent = "⏳ 保存中…";
      try {
        await api(`/api/tasks/${tid}/brief`, { method: "PUT", body: JSON.stringify(scFields()) });
        st.textContent = "";
        toast("💾 字段已保存");
      } catch (e) { st.textContent = "❌ " + (e.message || e); }
    };
    const rtField = box.querySelector("#sc-redo-text");
    if (rtField) rtField.onclick = () => scRedoLayer(tid, "text", rtField);
  } catch (e) {
    box.innerHTML = `<div class="warn">读取物料失败：${esc(e.message || e)}</div>`;
  }
}

function scFields() {
  const v = id => { const el = app.querySelector(id); return el ? el.value.trim() : ""; };
  return { main_title: v("#scf-main"), sub_title: v("#scf-sub"),
           small_text: v("#scf-small"), flavor_words: v("#scf-flavor") };
}

function sceneSetStatus(tid, text, cls) {
  if (!scForeground(tid)) return;                    // 别写进别的任务页面
  const el = app.querySelector("#sc-status");
  if (el) { el.textContent = text; el.className = "saved-status " + (cls || ""); }
}

async function watchSceneJob(tid, jobId) {
  if (SCENE_TIMERS[tid]) clearInterval(SCENE_TIMERS[tid]);
  const tick = async () => {
    let j;
    try { j = await api(`/api/scene/job/${jobId}`); } catch (e) { return; }
    const st = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
    st.jobId = jobId;
    st.stage = j.message || j.stage || j.status;
    if (j.status === "running") {
      const pv = scForeground(tid) ? app.querySelector("#sc-preview") : null;
      if (pv) {                                     // 生成中：占位骨架，让用户知道这里在出图
        pv.classList.remove("hidden");
        pv.innerHTML = `<div class="ph-big">
            <div class="ph-thumb"><span class="ph-spin"></span></div>
            <b>${esc(st.stage || "生成中…")}</b>
            <span class="ph-cap">图片生成中，完成后自动替换</span>
          </div>`;
        if (st.pending) st.pending.cover = st.stage || "生成中…";
        const stg = scForeground(tid) ? app.querySelector("#sc-stage") : null;
        if (stg) stg.classList.add("hidden");
      }
    }
    sceneSetStatus(tid, `${j.status === "running" ? "⏳" : j.status === "done" ? "✅" : "❌"} ${st.stage || ""}`,
                   j.status === "done" ? "ok" : j.status === "error" ? "bad" : "");
    if (j.status === "done" || j.status === "error") {
      clearInterval(SCENE_TIMERS[tid]);
      delete SCENE_TIMERS[tid];
      if (j.status === "done") {
        st.cover = j.cover;
        st.mid = j.material_id;
        const pv = scForeground(tid) ? app.querySelector("#sc-preview") : null;
        if (pv) pv.innerHTML = `<img class="sc-img" src="${j.image_url}">`;
        const use = scForeground(tid) ? app.querySelector("#sc-use") : null;
        if (use) use.disabled = false;
        const rep = j.report || {};
        const chk = (rep.checks || {});
        const rb = scForeground(tid) ? app.querySelector("#sc-report") : null;
        if (rb && j.skip_text) {
          rb.innerHTML = `<b>已跳过文字生成</b>：本次只产出底图（酒款＋风味物质）` +
            `<br><span class="dim">底图：${esc((j.scene || "").split("/").pop())}　` +
            `想加文字时再取消勾选生成一次，或用下面「🔤 重新生成文字层」</span>`;
        } else if (rb) {
          rb.innerHTML = `标题 ${rep.title ? rep.title.font_px + "px / 占幅宽 " + (rep.title.width_ratio * 100).toFixed(0) + "%" : "—"}` +
            ` · 图文相撞 ${chk.text_overlaps_bottle === false ? "无 ✔" : "有 ✘"}` +
            ` · 墨量 ${chk.text_ink_ratio != null ? (chk.text_ink_ratio * 100).toFixed(1) + "%" : "—"}` +
            (j.palette ? `<br>修饰条：${esc(j.palette)}` : "") +
            `<br><span class="dim">底图：${esc((j.scene || "").split("/").pop())}　封面：${esc((j.cover || "").split("/").pop())}</span>`;
        }
        SCENE_STATE[tid].selPlate = null;
        SCENE_STATE[tid].selText = null;
        toast(j.skip_text ? `✅ 底图已生成（跳过文字 · ${(j.elapsed || 0)}s）`
                          : `✅ 实拍场景封面已生成（${(j.elapsed || 0)}s）`);
        if (scForeground(tid)) loadSceneLibrary(tid).then(() => loadSceneHistory(tid));
      } else {
        sceneSetStatus(tid, `❌ ${j.message || "失败"}${j.stderr ? "：" + String(j.stderr).slice(-200) : ""}`, "bad");
        toast("❌ 生成失败，看下面状态栏");
      }
    }
  };
  await tick();
  SCENE_TIMERS[tid] = setInterval(tick, 2500);
}

async function resumeSceneJob(tid) {
  const st = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  if (st.jobId && !SCENE_TIMERS[tid]) {
    const j = await api(`/api/scene/job/${st.jobId}`).catch(() => null);
    if (j && j.status === "running") watchSceneJob(tid, st.jobId);
  }
}


// ---- 整景平移微调：底图可平移缩放，文字层不动；应用后由后端合成成品 ----
function scLoadLayers(tid, layers, coverUrl, coverMid) {
  const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  const stage = app.querySelector("#sc-stage");
  if (!stage || !layers || !layers.plate) return false;
  s.layers = layers;
  app.querySelector("#sc-preview").innerHTML = "";
  app.querySelector("#sc-preview").classList.add("hidden");
  stage.classList.remove("hidden");
  app.querySelector("#sc-adjust").classList.remove("hidden");
  const _v = "?v=" + Math.round((layers.mtime || 0) * 1000);
  app.querySelector("#sc-plate").src = layers.plate + _v;
  const bgEl = app.querySelector("#sc-bg");
  if (bgEl) bgEl.src = layers.plate + _v;
  const zr = app.querySelector("#sc-plate-zoom");
  if (zr && layers.zoom) { zr.min = Math.round((layers.zoom.min || 0.6) * 100); zr.max = Math.round((layers.zoom.max || 1.4) * 100); }
  app.querySelector("#sc-text").src = layers.text + _v;
  app.querySelector("#sc-guide").src = layers.guide + _v;
  if (!s.selFlavor) {                       // 恢复时带上这一包自带的风味层与建议透视
    s.flavor_url = layers.flavor_url || "";
    s.flavor_bbox = (layers.flavor || {}).bbox || null;
    s.flavorStamp = "?t=" + Math.round(layers.mtime || 0);
    const sug = ((layers.flavor || {}).tilt || {}).suggest_squash;
    const fsEl = app.querySelector("#sc-fsquash");
    if (fsEl && sug && !s.fsquashTouched) fsEl.value = Math.round(sug * 100);
  }
  const gimg = app.querySelector("#sc-guide");
  if (gimg) gimg.src = layers.guide + (layers.mtime ? "?v=" + Math.round(layers.mtime * 1000) : "");
  const slack = layers.slack || { x_pct: 30, y_pct: 30 };
  s.slack = slack;
  scSyncFlavorTilt(tid);
  scAlignTextToFrame(tid);
  return true;
}

function scApplyTransform(tid, retry) {
  const s = SCENE_STATE[tid] || {};
  const plate = app.querySelector("#sc-plate");
  const stageEl = app.querySelector("#sc-stage");
  if (!plate || !stageEl) return;
  if (stageEl.clientWidth < 10) {                 // 面板还没显示/未完成布局 → 等下一帧再算
    if (!retry || retry < 8) requestAnimationFrame(() => scApplyTransform(tid, (retry || 0) + 1));
    return;
  }
  const dx = Number(app.querySelector("#sc-dx").value);
  const dy = Number(app.querySelector("#sc-dy").value);
  const z = Number(app.querySelector("#sc-plate-zoom").value) / 100;
  const cv = (s.layers && s.layers.canvas) || { width: 1080, height: 1428 };
  const W = cv.width || 1080;
  const H = cv.height || 1428;
  const ps = (s.plate_size && s.plate_size.length === 2) ? s.plate_size
             : ((s.layers && s.layers.plate_size) ? s.layers.plate_size : [W * 1.34, H * 1.34]);
  const pw = ps[0] * z;
  const ph = ps[1] * z;
  // 与后端 plate_geometry 完全一致：x = (W-pw)/2 + (dx/100)*(pw-W)/2
  const x = (W - pw) / 2 * (1 + dx / 100);
  const y = (H - ph) / 2 * (1 + dy / 100);
  const sc = W / stageEl.clientWidth;            // 画布像素 → 屏显像素（与后端公式一致）
  plate.style.width = (pw / sc) + "px";
  plate.style.height = (ph / sc) + "px";
  plate.style.left = (x / sc) + "px";
  plate.style.top = (y / sc) + "px";
  const bgEl2 = app.querySelector("#sc-bg");
  if (bgEl2) {
    const blurCanvas = s.bg_blur || (s.layers && s.layers.bg_blur) || 12;      // 后端模糊半径（画布像素）
    bgEl2.style.filter = `blur(${(blurCanvas / sc).toFixed(2)}px)`;
  }
  // 风味表达层：与文字层同一套公式（绕自身 bbox 中心缩放 + 平移）
  const fEl = app.querySelector("#sc-flavor");
  const fSrc = (s.flavor_url || "");
  if (fEl) {
    if (fSrc) {
      fEl.classList.remove("hidden");
      if (fEl.getAttribute("src") !== fSrc + (s.flavorStamp || "")) {
        fEl.src = fSrc + (s.flavorStamp || "");
      }
      const fdx = Number(app.querySelector("#sc-fdx").value);
      const fdy = Number(app.querySelector("#sc-fdy").value);
      const fz = Number(app.querySelector("#sc-fzoom").value) / 100;
      const fb = (s.flavor_bbox && s.flavor_bbox.cx != null) ? s.flavor_bbox : { cx: 0.5, cy: 0.5 };
      const fsq = Number((app.querySelector("#sc-fsquash") || { value: 100 }).value) / 100;
      fEl.style.transformOrigin = `${(fb.cx * 100).toFixed(2)}% ${(fb.cy * 100).toFixed(2)}%`;
      fEl.style.transform = `translate(${fdx}%, ${fdy}%) scale(${fz}, ${(fz * fsq).toFixed(4)})`;
      app.querySelector("#sc-fdx-v").textContent = fdx;
      app.querySelector("#sc-fdy-v").textContent = fdy;
      app.querySelector("#sc-fzoom-v").textContent = fz.toFixed(2) + "×";
      const fsv = app.querySelector("#sc-fsquash-v");
      if (fsv) fsv.textContent = fsq.toFixed(2) + "×";
    } else {
      fEl.classList.add("hidden");
    }
  }

  // 文字层变换：绕"文字块中心"缩放 + 平移（与后端 compose_layers 同一套公式）
  const tEl = app.querySelector("#sc-text");
  const tdxEl = app.querySelector("#sc-tdx");
  if (tEl && tdxEl) {
    const tdx = Number(tdxEl.value), tdy = Number(app.querySelector("#sc-tdy").value);
    const tz = Number(app.querySelector("#sc-tzoom").value) / 100;
    const bb = (s.text_bbox && s.text_bbox.cx != null) ? s.text_bbox : { cx: 0.5, cy: 0.5 };
    tEl.style.transformOrigin = `${(bb.cx * 100).toFixed(2)}% ${(bb.cy * 100).toFixed(2)}%`;
    tEl.style.transform = `translate(${tdx}%, ${tdy}%) scale(${tz})`;
    const tzv = app.querySelector("#sc-tzoom-v");
    if (tzv) tzv.textContent = tz.toFixed(2) + "×";
  }
  app.querySelector("#sc-dx-v").textContent = dx;
  app.querySelector("#sc-dy-v").textContent = dy;
  app.querySelector("#sc-plate-zoom-v").textContent = z.toFixed(2) + "×";
}

function stage_rect(tid) {
  const stage = app.querySelector("#sc-stage");
  return stage ? stage.getBoundingClientRect() : { width: 540, height: 714 };
}


function scSyncFlavorTilt(tid) {
  const s = SCENE_STATE[tid] || {};
  const out = app.querySelector("#sc-fsquash-note");
  if (!out) return;
  const fstyle = (s.selFlavorItem && s.selFlavorItem.flavor && s.selFlavorItem.flavor.style)
              || (s.layers && s.layers.flavor && s.layers.flavor.style) || "cluster";
  const rowEl = app.querySelector("#sc-fsquash-row");
  const isDish = fstyle === "dish";
  if (rowEl) rowEl.classList.toggle("hidden", !isDish);             // 原料团不做透视压缩
  out.classList.toggle("hidden", !isDish);
  if (!isDish) { out.textContent = ""; return; }
  const it = s.selFlavorItem || (s.layers && s.layers.flavor ? { flavor: s.layers.flavor } : null);
  const tl = (it && it.flavor && it.flavor.tilt) || null;
  if (!tl || !tl.target) { out.textContent = ""; return; }
  const sq = Number((app.querySelector("#sc-fsquash") || { value: 100 }).value) / 100;
  out.innerHTML = `台面倾角 sinθ≈<b>${tl.target}</b>（${(Math.asin(Math.min(1, tl.target)) * 180 / Math.PI).toFixed(0)}°）`
    + `　碟子实测 ${tl.dish == null ? "—" : tl.dish}　建议压缩 ${tl.suggest_squash == null ? "—" : "×" + tl.suggest_squash}`
    + `　当前 ×${sq.toFixed(2)}`;
}


// 微调滑杆（整景平移 / 文字层 / 风味层）的取值必须跨重渲染保留：
// 保存正文、出图、切 tab 都会整页重建 DOM，不记住就会被 HTML 默认值（0 / 100）重置掉。
const SC_ADJ_KEYS = ["#sc-dx", "#sc-dy", "#sc-plate-zoom", "#sc-tdx", "#sc-tdy", "#sc-tzoom",
                     "#sc-fdx", "#sc-fdy", "#sc-fzoom", "#sc-fsquash"];

function scTextCanvasSize(tid) {
  const s = SCENE_STATE[tid] || {};
  const fromLib = ((s.library || {}).texts || []).find(x => x.rel_dir === s.selText)
               || ((s.library || {}).plates || []).find(x => x.rel_dir === s.selPlate);
  const cv = (s.layers && s.layers.canvas) || (fromLib && fromLib.canvas) || { width: 1080, height: 1428 };
  return { W: cv.width || 1080, H: cv.height || 1428 };
}

function scTextBoxPx(bb, W, H) {
  if (!bb || bb.left == null || bb.top == null) return null;
  const ratio = Math.abs(Number(bb.left)) <= 1.5 && Math.abs(Number(bb.top)) <= 1.5;
  return {
    left: ratio ? Number(bb.left) * W : Number(bb.left),
    top: ratio ? Number(bb.top) * H : Number(bb.top),
    cx: bb.cx != null ? Number(bb.cx) : (ratio ? Number(bb.left) + Number(bb.w || 0) / 2 : (Number(bb.left) + Number(bb.w || 0) / 2) / W),
    cy: bb.cy != null ? Number(bb.cy) : (ratio ? Number(bb.top) + Number(bb.h || 0) / 2 : (Number(bb.top) + Number(bb.h || 0) / 2) / H),
  };
}

function scApplyTextAnchorValues(tid, tzoom) {
  const s = SCENE_STATE[tid] || {};
  const { W, H } = scTextCanvasSize(tid);
  const bb = scTextBoxPx(s.text_bbox, W, H);
  const inner = (s.textFrame && s.textFrame.inner_tl)
    || [Math.round(W * 0.08) + 2, Math.round(H * 0.08) + 2];
  if (!bb) return false;
  const tz = Number(tzoom) || 1;
  const tx0 = Math.round(bb.cx * W - bb.cx * W * tz);
  const ty0 = Math.round(bb.cy * H - bb.cy * H * tz);
  const dx = (inner[0] - bb.left * tz - tx0) / W * 100;
  const dy = (inner[1] - bb.top * tz - ty0) / H * 100;
  const tdx = app.querySelector("#sc-tdx");
  const tdy = app.querySelector("#sc-tdy");
  const limX = tdx ? Math.abs(Number(tdx.max) || 25) : 25;
  const limY = tdy ? Math.abs(Number(tdy.max) || 25) : 25;
  if (tdx) tdx.value = (Math.round(Math.max(-limX, Math.min(limX, dx)) * 10) / 10).toFixed(1);
  if (tdy) tdy.value = (Math.round(Math.max(-limY, Math.min(limY, dy)) * 10) / 10).toFixed(1);
  return true;
}

async function scAlignTextToFrame(tid, opts) {
  const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  const tzEl = app.querySelector("#sc-tzoom");
  const tzoom = tzEl ? Number(tzEl.value) / 100 : 1;
  scApplyTextAnchorValues(tid, tzoom);
  scSaveAdjust(tid);
  scApplyTransform(tid);
  if ((opts && opts.fetch === false) || !s.selText) return;
  if (s._anchorDir === s.selText && s.textFrame && s.textFrame.measured && !(opts && opts.force)) return;
  try {
    const r = await api(`/api/tasks/${tid}/scene/anchor`, {
      method: "POST",
      body: JSON.stringify({ dir: s.selText, text_zoom: tzoom }),
    });
    if (!r || r.error) return;
    s.textFrame = Object.assign({}, r.frame || {}, { measured: true });
    if (r.text_bbox) s.text_bbox = r.text_bbox;
    s._anchorDir = s.selText;
    const tzNow = tzEl ? Number(tzEl.value) / 100 : tzoom;
    scApplyTextAnchorValues(tid, tzNow);
    scSaveAdjust(tid);
    scApplyTransform(tid);
  } catch (e) {}
}

function scAdjStoreKey(tid) { return "wsc-scene-adj:" + tid; }

function scAdjPayload(tid) {
  const s = SCENE_STATE[tid] || {};
  return {
    adj: s.adj || {},
    guide: s.guide,
    selPlate: s.selPlate || "",
    selText: s.selText || "",
    selFlavor: s.selFlavor || "",
    at: Date.now(),
  };
}

const SC_ADJ_PUT = {};
function scPersistAdjust(tid, immediate) {
  const payload = scAdjPayload(tid);
  try { localStorage.setItem(scAdjStoreKey(tid), JSON.stringify(payload)); } catch (e) {}
  const send = () => api(`/api/tasks/${tid}/scene/adjust`, {
    method: "PUT", body: JSON.stringify(payload),
  }).catch(() => {});
  clearTimeout(SC_ADJ_PUT[tid]);
  if (immediate) send();
  else SC_ADJ_PUT[tid] = setTimeout(send, 400);
}

function scLoadStoredAdjust(tid) {
  const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  if (s.adj) { s._adjLocal = true; return true; }
  try {
    const p = JSON.parse(localStorage.getItem(scAdjStoreKey(tid)) || "null");
    if (p && p.adj) {
      s.adj = p.adj;
      if (p.guide !== undefined) s.guide = p.guide;
      if (p.selPlate) s.selPlate = s.selPlate || p.selPlate;
      if (p.selText) s.selText = s.selText || p.selText;
      if (p.selFlavor) s.selFlavor = s.selFlavor || p.selFlavor;
      s._adjLocal = true;
      return true;
    }
  } catch (e) {}
  return false;
}

function scAdoptAdjust(tid, p, fromServer) {
  if (!p || !p.adj) return false;
  const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  if (fromServer && s._adjLocal) return false;
  s.adj = p.adj;
  if (p.guide !== undefined) s.guide = p.guide;
  if (p.selPlate) s.selPlate = s.selPlate || p.selPlate;
  if (p.selText) s.selText = s.selText || p.selText;
  if (p.selFlavor) s.selFlavor = s.selFlavor || p.selFlavor;
  if (!fromServer) s._adjLocal = true;
  return true;
}

function scAdjFromTransform(t) {
  if (!t) return null;
  const map = {}, set = (sel, v) => { if (v != null && v !== "") map[sel] = String(v); };
  set("#sc-dx", t.dx); set("#sc-dy", t.dy);
  if (t.zoom != null) set("#sc-plate-zoom", Math.round(Number(t.zoom) * 100));
  set("#sc-tdx", t.text_dx); set("#sc-tdy", t.text_dy);
  if (t.text_zoom != null) set("#sc-tzoom", Math.round(Number(t.text_zoom) * 100));
  set("#sc-fdx", t.flavor_dx); set("#sc-fdy", t.flavor_dy);
  if (t.flavor_zoom != null) set("#sc-fzoom", Math.round(Number(t.flavor_zoom) * 100));
  if (t.flavor_squash != null) set("#sc-fsquash", Math.round(Number(t.flavor_squash) * 100));
  return map;
}

function scSaveAdjust(tid) {
  const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  s.adj = s.adj || {};
  SC_ADJ_KEYS.forEach(sel => {
    const el = app.querySelector(sel);
    if (el) s.adj[sel] = el.value;
  });
  const gt = app.querySelector("#sc-guide-toggle");
  if (gt) s.guide = gt.checked;
  scPersistAdjust(tid);
}

function scRestoreAdjust(tid) {
  const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  if (s.adj) {                                   // 有记录 → 还原（这就是"别重置"）
    SC_ADJ_KEYS.forEach(sel => {
      if (sel === "#sc-tdx" || sel === "#sc-tdy") return;  // 文字位移始终按红框左上重算
      const el = app.querySelector(sel);
      if (el && s.adj[sel] !== undefined && s.adj[sel] !== null) el.value = s.adj[sel];
    });
  } else {
    scSaveAdjust(tid);                           // 第一次：把默认值记下来，后续以它为准
  }
  const gt = app.querySelector("#sc-guide-toggle");
  if (gt && s.guide !== undefined) gt.checked = s.guide;
  scSyncGuide();
  scAlignTextToFrame(tid);                       // 文字层默认贴红框左上
}

function scSyncGuide() {
  const gt = app.querySelector("#sc-guide-toggle");
  const on = !gt || gt.checked;
  ["#sc-guide", "#sc-guide-frame"].forEach(sel => {
    const el = app.querySelector(sel);
    if (el) el.classList.toggle("hidden", !on);
  });
}

function scBindPlateDrag(tid) {
  const stage = app.querySelector("#sc-stage");
  if (!stage || stage.dataset.dragBound === "1") return;
  stage.dataset.dragBound = "1";
  let dragging = false, startX = 0, startY = 0, startDx = 0, startDy = 0;

  const clamp = (el, v) => {
    const lo = Number(el.min), hi = Number(el.max);
    return Math.max(lo, Math.min(hi, Math.round(v)));
  };

  stage.addEventListener("pointerdown", (ev) => {
    if (ev.button != null && ev.button !== 0) return;
    if (stage.classList.contains("hidden")) return;
    const dxEl = app.querySelector("#sc-dx");
    const dyEl = app.querySelector("#sc-dy");
    if (!dxEl || !dyEl) return;
    dragging = true;
    startX = ev.clientX; startY = ev.clientY;
    startDx = Number(dxEl.value); startDy = Number(dyEl.value);
    try { stage.setPointerCapture(ev.pointerId); } catch (e) {}
    stage.classList.add("dragging");
    ev.preventDefault();
  });
  stage.addEventListener("pointermove", (ev) => {
    if (!dragging) return;
    const dxEl = app.querySelector("#sc-dx");
    const dyEl = app.querySelector("#sc-dy");
    if (!dxEl || !dyEl) return;
    const s = SCENE_STATE[tid] || {};
    const cv = (s.layers && s.layers.canvas) || { width: 1080, height: 1428 };
    const W = cv.width || 1080, H = cv.height || 1428;
    const z = Number((app.querySelector("#sc-plate-zoom") || { value: 100 }).value) / 100;
    const ps = (s.plate_size && s.plate_size.length === 2) ? s.plate_size
             : ((s.layers && s.layers.plate_size) ? s.layers.plate_size : [W * 1.34, H * 1.34]);
    const pw = ps[0] * z, ph = ps[1] * z;
    if (stage.clientWidth < 10) return;
    const sc = W / stage.clientWidth;
    const denomX = (W - pw) / 2, denomY = (H - ph) / 2;
    const dCanvasX = (ev.clientX - startX) * sc;
    const dCanvasY = (ev.clientY - startY) * sc;
    if (Math.abs(denomX) >= 0.5) dxEl.value = clamp(dxEl, startDx + 100 * dCanvasX / denomX);
    if (Math.abs(denomY) >= 0.5) dyEl.value = clamp(dyEl, startDy + 100 * dCanvasY / denomY);
    scSaveAdjust(tid);
    scApplyTransform(tid);
    ev.preventDefault();
  });
  const endDrag = () => {
    if (!dragging) return;
    dragging = false;
    stage.classList.remove("dragging");
    scSaveAdjust(tid);
  };
  stage.addEventListener("pointerup", endDrag);
  stage.addEventListener("pointercancel", endDrag);
  stage.addEventListener("dragstart", (ev) => ev.preventDefault());
}

function scBindAdjust(tid) {
  const box = app.querySelector("#sc-adjust");
  if (!box || box.dataset.bound === "1") return;
  box.dataset.bound = "1";
  ["#sc-dx", "#sc-dy", "#sc-plate-zoom", "#sc-tdx", "#sc-tdy", "#sc-tzoom",
   "#sc-fdx", "#sc-fdy", "#sc-fzoom", "#sc-fsquash"].forEach(sel => {
    const el = app.querySelector(sel);
    if (el) el.addEventListener("input", () => {
      const s2 = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
      (s2.adj = s2.adj || {})[sel] = el.value;       // ★ 立刻记住，重渲染后还原
      if (sel === "#sc-fsquash") s2.fsquashTouched = true;
      if (sel === "#sc-tzoom") scAlignTextToFrame(tid, { fetch: false });
      else scApplyTransform(tid);
    });
  });
  const gt = app.querySelector("#sc-guide-toggle");
  if (gt) {
    gt.onchange = () => { scSyncGuide(); scSaveAdjust(tid); };
    scSyncGuide();
  }
  app.querySelector("#sc-reset").onclick = () => {
    app.querySelector("#sc-dx").value = 0;
    app.querySelector("#sc-dy").value = 0;
    app.querySelector("#sc-plate-zoom").value = 100;
    app.querySelector("#sc-tzoom").value = 100;
    app.querySelector("#sc-fdx").value = 0;
    app.querySelector("#sc-fdy").value = 0;
    app.querySelector("#sc-fzoom").value = 100;
    app.querySelector("#sc-fsquash").value = 100;
    scSaveAdjust(tid);                                // 复位＝新状态，重建后保持复位
    scSyncFlavorTilt(tid);
    scAlignTextToFrame(tid, { fetch: false });
  };
  scRestoreAdjust(tid);                               // 绑定完就把上次的取值还原回来

  app.querySelector("#sc-apply").onclick = async () => {
    const s = SCENE_STATE[tid] || {};
    if (!s.selPlate || !s.selText) { sceneSetStatus(tid, "⚠️ 先在上面各选一张底图和文字层", "bad"); return; }
      const fsqEl = app.querySelector("#sc-fsquash");
    const btn = app.querySelector("#sc-apply");
    if (btn.dataset.busy === "1") return;
    btn.dataset.busy = "1"; btn.disabled = true;
    const log = app.querySelector("#sc-adj-log");
    log.textContent = "⏳ 拼接中…";
    try {
      const r = await api(`/api/tasks/${tid}/scene/compose`, {
        method: "POST",
        body: JSON.stringify({ plate: s.selPlate, text: s.selText,
          dx: Number(app.querySelector("#sc-dx").value),
          dy: Number(app.querySelector("#sc-dy").value),
          zoom: Number(app.querySelector("#sc-plate-zoom").value) / 100,
          text_dx: Number(app.querySelector("#sc-tdx").value),
          text_dy: Number(app.querySelector("#sc-tdy").value),
          text_zoom: Number(app.querySelector("#sc-tzoom").value) / 100,
          flavor_dx: Number(app.querySelector("#sc-fdx").value),
          flavor_dy: Number(app.querySelector("#sc-fdy").value),
          flavor: s.selFlavor || "",
          flavor_zoom: Number(app.querySelector("#sc-fzoom").value) / 100,
          flavor_squash: fsqEl ? Number(fsqEl.value) / 100 : 1.0 }),
      });
      s.mid = r.material_id;
      s.cover = r.output;
      s.selCover = r.material_id;
      log.innerHTML = `✅ 已拼接：<span class="dim">${esc(r.rel_path)}</span>`;
      const use = app.querySelector("#sc-use");
      if (use) use.disabled = false;
      toast("✅ 已拼接出最终图");
      scSaveAdjust(tid);
      scPersistAdjust(tid, true);
      loadSceneHistory(tid);
    } catch (e) {
      log.textContent = "❌ " + (e.message || e);
    } finally {
      btn.dataset.busy = "0"; btn.disabled = false;
    }
  };
}



async function scDeleteLayer(tid, dir) {
  const s = SCENE_STATE[tid] || {};
  const short = dir.split("/").pop();
  if (!confirm(`删除图层包 ${short}？\n底图、文字层、参考线、final 会一起删掉，不可恢复。`)) return;
  try {
    const r = await api(`/api/tasks/${tid}/scene/layers/delete`, {
      method: "POST", body: JSON.stringify({ dir }) });
    if (s.selPlate === dir) { s.selPlate = null; s.selText = null; s.layers = null; }
    if (s.selText === dir) { s.selText = null; }
    toast(`🗑 已删除 ${short}（释放 ${(r.freed_bytes / 1048576).toFixed(1)}MB` +
          (r.materials_removed ? `，清掉 ${r.materials_removed} 条素材` : "") +
          (r.cover_cleared ? "，正式封面已清空" : "") + "）");
    await loadSceneLibrary(tid);
    await loadSceneHistory(tid);
    const st = document.querySelector("#sc-stage");
    if (st && !s.selPlate) st.classList.add("hidden");
  } catch (e) {
    toast("❌ " + (e.message || e));
  }
}

async function scPruneLayers(tid) {
  const keep = prompt("保留最近几个图层包？（其余删除；含正式封面的会保留）", "3");
  if (keep === null) return;
  const n = parseInt(keep, 10);
  if (!Number.isFinite(n) || n < 1) { toast("⚠️ 请输入 ≥1 的数字"); return; }
  try {
    const r = await api(`/api/tasks/${tid}/scene/layers/prune`, {
      method: "POST", body: JSON.stringify({ keep: n }) });
    toast(`🧹 清理完成：删除 ${r.removed.length} 个图层包，释放 ${(r.freed_bytes / 1048576).toFixed(1)}MB`);
    const s = SCENE_STATE[tid] || {};
    if (r.removed.includes((s.selPlate || "").split("/").pop())) { s.selPlate = null; s.selText = null; }
    await loadSceneLibrary(tid);
    await loadSceneHistory(tid);
  } catch (e) {
    toast("❌ " + (e.message || e));
  }
}

function scLayerLabel(it) {
  const bits = [];
  if (it.derivedTag === "text") bits.push("重排文字");
  else if (it.derivedTag === "plate") bits.push("重拍底图");
  else if (it.derivedTag === "flavor") bits.push("风味层");
  if (it.kind) bits.push(it.kind === "cream-stone-empty" ? "空场景" : "实景");
  if (it.camera) bits.push(it.camera);
  if (it.accent) bits.push(it.accent === "label" ? "酒标色" : "签名红");
  const t = it.mtime ? new Date(it.mtime * 1000).toTimeString().slice(0, 8)
                     : (it.createdAt || "").slice(11, 19);
  return [t, bits.join("·")].filter(Boolean).join(" ");
}

async function loadSceneLibrary(tid) {
  const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  const fg = scForeground(tid);
  try { s.library = await api(`/api/tasks/${tid}/scene/library`); }
  catch (e) { s.library = { plates: [], texts: [] }; }
  // 记住上次选的图层；包已不在再回退到最新一张
  const has = (list, dir) => (list || []).some(x => x.rel_dir === dir);
  if (s.selPlate && !has(s.library.plates, s.selPlate)) s.selPlate = null;
  if (s.selText && !has(s.library.texts, s.selText)) s.selText = null;
  if (s.selFlavor && !has(s.library.flavors, s.selFlavor)) s.selFlavor = null;
  if (!s.selPlate && s.library.plates.length) s.selPlate = s.library.plates[0].rel_dir;
  if (!s.selText && s.library.texts.length) s.selText = s.library.texts[0].rel_dir;
  if (fg) scShowStage(tid);
  return s.library;
}

// 实拍场景 tab 的「封面素材」库：与「封面创作」tab 同一份数据、同一份选中状态
async function loadSceneMaterials(tid) {
  const box = app.querySelector("#sc-materials");
  if (!box) return;
  let d;
  try { d = await api(`/api/tasks/${tid}`); } catch (e) { return; }
  if (routeTaskId() !== tid) return;
  const st = viewState(tid);
  // 实拍场景 tab 只留「物料图」（正式版/草稿版都在封面创作 tab 里看），并放在成品记录下方
  // 这一组自带「🍾 物料图」标题与说明，所以不再套一层标题
  box.innerHTML = coverMaterialsHTML(d.images || [], st.selImage, d.task || {}, d.gen_job || null, ["asset"])
    || `<div class="no-cards">本任务还没有物料图（上传的酒瓶 / 参考图会出现在这里）。</div>`;
  const sync = () => {
    app.querySelectorAll("#cover-materials [data-img], #sc-materials [data-img]").forEach(x =>
      x.classList.toggle("sel", +x.dataset.img === st.selImage));       // 两个 tab 的高亮一起跟
    const ss = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
    ss.mid = st.selImage || ss.mid || null;                             // 选中即可「设为正式封面」
    const use = app.querySelector("#sc-use");
    if (use && ss.mid) use.disabled = false;
  };
  box.querySelectorAll("[data-img]").forEach(b => {
    b.onclick = () => {
      st.selImage = +b.dataset.img;
      sync();
      // 实拍场景 tab：点一张物料图 = 锁定它为这条封面的来源图
      if (b.dataset.path) lockSceneSource(tid, { kind: "asset", name: b.dataset.name || "", path: b.dataset.path });
    };
  });
  sync();
}

function scShowStage(tid) {
  const s = SCENE_STATE[tid] || {};
  if (!scForeground(tid)) return;                    // 只画当前这条任务的预览
  const pick = (list, dir) => (list || []).find(x => x.rel_dir === dir);
  const lib = s.library || { plates: [], texts: [] };
  const plate = pick(lib.plates, s.selPlate);
  const text = pick(lib.texts, s.selText);
  const stage = app.querySelector("#sc-stage");
  if (!stage) return;
  if (!plate) { stage.classList.add("hidden"); return; }
  stage.classList.remove("hidden");
  app.querySelector("#sc-preview").classList.add("hidden");
  const adj = app.querySelector("#sc-adjust");
  if (adj) adj.classList.remove("hidden");
  const pimg = app.querySelector("#sc-plate");
  const bimg = app.querySelector("#sc-bg");
  const timg = app.querySelector("#sc-text");
  const pv = "?v=" + Math.round((plate.mtime || 0) * 1000);      // 防浏览器缓存：重出/换包后立刻显新图
  pimg.src = plate.url + pv;
  if (bimg) bimg.src = plate.url + pv;
  if (timg) timg.src = text ? text.url + "?v=" + Math.round((text.mtime || 0) * 1000) : "";
  s.text_bbox = (text && text.text_bbox) || {};
  if (s.selFlavor) {                       // 已单独选过风味层 → 保持那一层，不被底图覆盖
    const fit = ((s.library || {}).flavors || []).find(x => x.rel_dir === s.selFlavor);
    s.flavor_url = fit ? fit.url : "";
    s.flavor_bbox = (fit && fit.flavor) ? fit.flavor.bbox : null;
    s.flavorStamp = fit ? "?t=" + Math.round(fit.mtime || 0) : "";
  } else {                                 // 否则用底图包自带的风味层
    s.flavor_url = plate.flavor_url || "";
    s.flavor_bbox = (plate.flavor || {}).bbox || null;
    s.flavorStamp = "?t=" + Math.round(plate.mtime || 0);
    const sug = ((plate.flavor || {}).tilt || {}).suggest_squash;
    const fsEl = app.querySelector("#sc-fsquash");
    if (fsEl && sug && !s.fsquashTouched) fsEl.value = Math.round(sug * 100);
  }
  scSyncFlavorTilt(tid);
  s.flavor_bbox = (plate.flavor && plate.flavor.bbox) || {};
  const ts = (text && text.text_shift_pct) || 25;
  ["#sc-tdx", "#sc-tdy"].forEach(sel => { const el = app.querySelector(sel); if (el) { el.min = -ts; el.max = ts; } });
  const tzr = app.querySelector("#sc-tzoom");
  if (tzr && text && text.text_zoom) { tzr.min = Math.round(text.text_zoom.min * 100); tzr.max = Math.round(text.text_zoom.max * 100); }
  s.slack = plate.slack || {};
  s.bg_blur = plate.bg_blur || 12;
  s.plate_size = plate.plate_size || [];
  const zr = app.querySelector("#sc-plate-zoom");
  if (zr && plate.zoom) { zr.min = Math.round(plate.zoom.min * 100); zr.max = Math.round(plate.zoom.max * 100); }
  const log = app.querySelector("#sc-adj-log");
  if (log) log.innerHTML = `<span class="dim">底图：${esc(scLayerLabel(plate))}　文字层：${esc(text ? scLayerLabel(text) : "（未选）")}</span>`;
  s._anchorDir = null;                               // 换文字层后重新量红框
  scAlignTextToFrame(tid);
}


async function scRedoLayer(tid, layer, btn, opts = {}) {
    const unified = !!opts.unified;                 // 固定走 ImgAPI 统一模式
    const s = SCENE_STATE[tid] || {};
    const dir = layer === "text" ? (s.selText || "") : (s.selPlate || "");
    const setRedoStatus = (text, html) => {
      const status = app.querySelector("#sc-redo-status");
      const fieldSt = layer === "text" ? app.querySelector("#scf-status") : null;
      if (html) { if (status) status.innerHTML = html; if (fieldSt) fieldSt.innerHTML = html; }
      else { if (status) status.textContent = text || ""; if (fieldSt) fieldSt.textContent = text || ""; }
    };
    if (!dir) { setRedoStatus("⚠️ 先选一张" + (layer === "text" ? "文字层" : "底图")); return; }
    if (btn.dataset.busy === "1") return;
    btn.dataset.busy = "1"; btn.disabled = true;
    scPending(tid, layer, layer === "text" ? "⏳ 文字层生成中…" : "⏳ 底图生成中…");
    await loadSceneHistory(tid);                    // 立刻在对应那列插入占位格
    setRedoStatus(layer === "text" ? "⏳ 正在重排文字层…（几秒）"
        : (unified ? "⏳ ImgAPI 统一模式重出底图…（酒款＋风味 · 官方渠道 约 20 积分/次 · 1–3 分钟）"
                   : "⏳ 正在重拍酒款底图…（沿用该包模式 · 约 30–60 秒）"));
    try {
      const body = { dir, layer, fields: scFields(),
        tone: (app.querySelector("#sc-tone") || {}).value || "",
        mode: scMode(),
        seed: (app.querySelector("#sc-seed") || {}).value || "",
        camera: (app.querySelector("#sc-camera") || {}).value || "wallL" };
      if (unified) {                                // 固定统一模式 + 丢掉遗留的独立风味层
        body.kind = SCENE_KIND;
        body.drop_flavor = true;
      }
      const r = await api(`/api/tasks/${tid}/scene/relayer`, { method: "POST", body: JSON.stringify(body) });
      scPending(tid, layer, null);
      const nd = r.new_dir || dir;
      if (layer === "text") { SCENE_STATE[tid].selText = nd; }
      else {
        SCENE_STATE[tid].selPlate = nd;
        if (unified) {                              // 新底图已含风味物质：清掉旧的风味层选择
          SCENE_STATE[tid].selFlavor = null;
          SCENE_STATE[tid].selFlavorItem = null;
          SCENE_STATE[tid].flavor_url = "";
          SCENE_STATE[tid].flavor_bbox = null;
        }
      }
      if (r.layers) {
        SCENE_STATE[tid].layers = r.layers;
        SCENE_STATE[tid].layers.rel_dir = nd;
        scLoadLayers(tid, SCENE_STATE[tid].layers);
      }
      await loadSceneLibrary(tid);
      await loadSceneHistory(tid);          // 关键：重画三列缩略图（否则一直是旧图）
      const nm = (r.new_dir || "").split("/").pop() || "";
      setRedoStatus(null, `✅ ${layer === "text" ? "文字层" : "底图"}已重出，新图层包 <span class="dim">${esc(nm)}</span>（旧版仍留在列表里）` +
          (unified ? `<br><span class="dim">ImgAPI 统一模式（${esc(r.kind || SCENE_KIND)}）` +
                     `${(r.dropped_flavor || []).length ? " · 已移除旧的独立风味层：" + esc((r.dropped_flavor || []).join("、")) : ""}</span>` : ""));
      toast(layer === "text" ? "🔤 文字层已按当前字段重排"
                             : (unified ? "🆕 底图已用 ImgAPI 统一模式重出（含风味物质）" : "🖼 酒款底图已重拍"));
    } catch (e) {
      setRedoStatus("❌ " + (e.message || e));
    } finally {
      btn.dataset.busy = "0"; btn.disabled = false;
      if ((SCENE_STATE[tid].pending || {})[layer]) { scPending(tid, layer, null); await loadSceneHistory(tid); }
    }

}

async function loadSceneHistory(tid) {
  if (!scForeground(tid)) return;                    // 别的任务的页面别动
  const box = app.querySelector("#sc-history");
  if (!box) return;
  let d;
  try { d = await api(`/api/tasks/${tid}/scene/history`); }
  catch (e) { box.innerHTML = `<div class="warn">读取生成记录失败：${esc(e.message || e)}</div>`; return; }
  const s = SCENE_STATE[tid] || (SCENE_STATE[tid] = {});
  const task = s.task || {};
  if (d.last_adjust && scAdoptAdjust(tid, d.last_adjust, true)) scRestoreAdjust(tid);
  const sel = s.sel || null;
  const blk = (title, hint, list) => {
    if (!list.length) return "";
    return `<div class="mat-block"><h2>${title} <span class="mat-count">${list.length}</span></h2>
      <p class="mat-hint">${hint}</p>
      <div class="img-grid cols-6">${imgGridHTML(list, sel, task, null)}</div></div>`;
  };
  if (d.layers && d.layers.plate && !(SCENE_STATE[tid] || {}).layers) {
    scLoadLayers(tid, d.layers);          // 刷新后恢复微调面板（用最新的图层包）
  }
  const lib = s.library || { plates: [], texts: [] };
  const pick = (title, hint, list, selKey, kind, extra = "") => `
    <div class="mat-block sc-pick"><h2>${title} <span class="mat-count">${list.length}</span>${extra}</h2>
      <div class="img-grid cols-4">${(s.pending && s.pending[kind]
        ? scPlaceholderCell(s.pending[kind]) : "")}${list.map(it => `
        <div class="img-cell ${s[selKey] === it.rel_dir ? 'sel' : ''}">
          <button class="img-item" data-pick="${kind}" data-dir="${esc(it.rel_dir)}" title="${esc(it.rel_dir)}">
            <img src="${esc(it.url + '?t=' + Math.round(it.mtime || 0))}" alt="">
            <span class="img-name"><span class="note">${esc(scLayerLabel(it))}</span></span>
          </button>
          <button class="img-zoom" data-zoom="${esc(it.url)}"
                  data-zoom-name="${esc(scLayerLabel(it))}" data-zoom-path="${esc(it.rel_dir)}"
                  title="放大查看这一层（不影响选中）">🔍</button>
          <button class="img-del" data-del-layer="${esc(it.rel_dir)}" title="删除这个图层包（底图+文字层一起删）">🗑</button>
        </div>`).join("") || '<div class="no-cards">还没有，先生成一次。</div>'}
      </div></div>`;
  box.innerHTML = `<h2 class="sc-layers-title">图层选择
      <button id="sc-prune" class="btn mini" title="只保留最近 N 个图层包">🧹 清理旧图层包</button></h2>
    <div class="actions" style="margin:6px 0 10px">
      <button id="sc-redo-plate-unified" class="btn mini primary"
              title="固定用 ImgAPI 统一模式重出底图：gpt-image-2.5-flare · 9:16 · 1K · 官方渠道（约 20 积分/次）。酒款＋风味物质一次生成，自动丢弃该包遗留的独立风味层，避免风味出现两份。文字层不动">🆕 重出底图 · ImgAPI 统一模式（推荐）</button>
      <button id="sc-redo-plate" class="btn mini"
              title="沿用所选图层包自己的模式（旧包＝百炼 Qwen、不含风味物质；统一模式包＝ImgAPI）。文字层不动">🖼 重出底图 · 沿用该包模式</button>
    </div>
    <div id="sc-redo-status" class="saved-status"></div>
    <div class="sc-pickers">
      ${pick("🖼 底图", "决定酒款的位置/大小（1.34× 冗余，可平移缩放）", lib.plates, "selPlate", "plate",
        `<button id="sc-plate-upload-btn" class="btn mini" style="margin-left:8px"
                 title="传一张自己的图当底图（照片 / 截图 / 别处生成的场景图都行）：存进本任务 renders/ 并生成完整图层包（底图 + 文字层 + 参考线），入库后可选、可平移缩放、可叠字合成">⬆ 上传底图</button>
         <input id="sc-plate-upload" type="file" accept="image/*" hidden>`)}
      ${pick("🔤 文字层", "决定标题/副标题排版（透明底）", lib.texts, "selText", "text")}
    </div>
    <h2 class="sc-layers-title" style="margin-top:12px">成品记录 <span class="mat-count">${(d.cover || []).length}</span></h2>
    <div class="img-grid cols-6">${imgGridHTML(d.cover || [], s.selCover || null, task, null) || ""}</div>
    ${(d.total ? "" : '<div class="no-cards">这个任务还没生成过实拍场景封面。</div>')}`;

  // 底图 / 文字层的点选
  box.querySelectorAll("[data-pick]").forEach(btn => {
    btn.onclick = async () => {
      const kind = btn.dataset.pick, dir = btn.dataset.dir;
      const list = kind === "plate" ? lib.plates : (kind === "text" ? lib.texts : (lib.flavors || []));
      const item = list.find(x => x.rel_dir === dir);
      if (!item) return;
      if (kind === "plate") { s.selPlate = dir; s.selPlateItem = item; }
      else if (kind === "text") { s.selText = dir; s.selTextItem = item; }
      else {                                      // 风味层可来自另一个图层包
        s.selFlavor = dir; s.selFlavorItem = item;
        s.flavor_url = item.url;
        s.flavor_bbox = item.flavor ? item.flavor.bbox : null;
        s.flavorStamp = "?t=" + Math.round(item.mtime || 0);
        const sug = item.flavor && item.flavor.tilt && item.flavor.tilt.suggest_squash;
        const fs = app.querySelector("#sc-fsquash");
        if (fs && sug) { fs.value = Math.round(sug * 100); scSyncFlavorTilt(tid); }
      }
      box.querySelectorAll(`[data-pick="${kind}"]`).forEach(b =>
        b.closest(".img-cell").classList.toggle("sel", b.dataset.dir === dir));
      scShowStage(tid);
    };
  });
  // 图层包的 🗑
  box.querySelectorAll("[data-del-layer]").forEach(btn => {
    btn.onclick = (ev) => { ev.stopPropagation(); scDeleteLayer(tid, btn.dataset.delLayer); };
  });
  // 图层包的 🔍：放大看这一层（stopPropagation，避免顺手把它选中）
  box.querySelectorAll("[data-zoom]").forEach(btn => {
    btn.onclick = (ev) => {
      ev.stopPropagation(); ev.preventDefault();
      openLightbox(btn.dataset.zoom, btn.dataset.zoomName || "", btn.dataset.zoomPath || "");
    };
  });
  const fgo = app.querySelector("#sc-flavor-go");
  if (fgo) fgo.onclick = async () => {
    const s = SCENE_STATE[tid] || {};
    if (!s.selPlate) {
      const st0 = app.querySelector("#sc-redo-status");
      if (st0) st0.textContent = "⚠️ 先选一张底图（风味层在该底图包上派生新包）";
      return;
    }
    if (fgo.dataset.busy === "1") return;
    fgo.dataset.busy = "1"; fgo.disabled = true;
    const flog = () => app.querySelector("#sc-redo-status");
    scPending(tid, "flavor", "⏳ 风味层生成中…");
    await loadSceneHistory(tid);
    if (flog()) flog().textContent = "⏳ 生成风味原料图中（约 20–40 秒）…";
    try {
      const r = await api(`/api/tasks/${tid}/scene/flavor`, {
        method: "POST", body: JSON.stringify({ dir: s.selPlate, mode: scMode(),
          style: "cluster", seed: (app.querySelector("#sc-seed") || {}).value || "",
          fields: scFields() }) });
      scPending(tid, "flavor", null);
      s.selFlavor = r.dir || s.selFlavor;
      s.selFlavorItem = null;
      s.flavor_url = r.url;
      s.flavor_bbox = (r.flavor && r.flavor.bbox) || {};
      s.flavorStamp = "?t=" + Date.now();
      toast("🍽 风味原料图已更新，位置可在下面微调");
      await loadSceneLibrary(tid);
      await loadSceneHistory(tid);          // 重画三列，让新风味层立刻可见
      scShowStage(tid);
      const lg = app.querySelector("#sc-redo-status");   // 与另外两个按钮共用状态位
      const nm = (r.dir || "").split("/").pop() || "";
      if (lg) lg.innerHTML = `✅ 风味层已重出，新图层包 <span class="dim">${esc(nm)}</span>` +
        (r.flavor && r.flavor.flavors ? `（${esc(r.flavor.flavors.join("、"))}）` : "");
    } catch (e) {
      if (flog()) flog().textContent = "❌ " + (e.message || e);
    } finally {
      fgo.dataset.busy = "0"; fgo.disabled = false;
      if ((SCENE_STATE[tid].pending || {}).flavor) {
        scPending(tid, "flavor", null);
        await loadSceneHistory(tid);
      }
    }
  };

  const prune = app.querySelector("#sc-prune");
  if (prune) prune.onclick = () => scPruneLayers(tid);

  const redo = (layer, btn, opts) => scRedoLayer(tid, layer, btn, opts);
  const upBtn = app.querySelector("#sc-plate-upload-btn");
  const upInput = app.querySelector("#sc-plate-upload");
  if (upBtn && upInput) {
    upBtn.onclick = () => { if (!upBtn.dataset.busy) upInput.click(); };
    upInput.onchange = async () => {
      const file = upInput.files && upInput.files[0];
      upInput.value = "";
      if (!file) return;
      upBtn.dataset.busy = "1";
      upBtn.style.opacity = ".6";
      const status = app.querySelector("#sc-redo-status");
      if (status) status.textContent = "⏳ 上传底图并生成图层包…（几秒，不上传任何第三方）";
      try {
        const fd = new FormData();
        fd.append("file", file);
        fd.append("preset", (app.querySelector("#sc-preset") || {}).value || "studio-white");
        fd.append("accent", (app.querySelector("#sc-accent") || {}).value || "label");
        fd.append("tone", (app.querySelector("#sc-tone") || {}).value || "");
        const r = await api(`/api/tasks/${tid}/scene/plate-upload`, { method: "POST", body: fd });
        if (r.layers) {
          s.selPlate = r.layers.rel_dir;
          s.layers = r.layers;
          scLoadLayers(tid, r.layers);
        }
        await loadSceneLibrary(tid);
        await loadSceneHistory(tid);      // 重画三列缩略图，新底图立刻出现在列表最前面
        const st2 = app.querySelector("#sc-redo-status");
        if (st2) st2.innerHTML = `✅ 底图已上传入库：<span class="dim">${esc(((r.layers || {}).rel_dir || "").split("/").pop())}</span>` +
          `<br><span class="dim">底图 + 文字层已生成，右侧可平移/缩放后合成；原始图存在工作区 renders/</span>`;
        toast("⬆ 底图已上传并入库");
      } catch (e) {
        if (status) status.textContent = "❌ " + (e.message || e);
      } finally {
        upBtn.dataset.busy = "";
        upBtn.style.opacity = "";
      }
    };
  }
  const rt = app.querySelector("#sc-redo-text");
  if (rt) rt.onclick = () => redo("text", rt);
  const rp = app.querySelector("#sc-redo-plate");
  if (rp) rp.onclick = () => redo("plate", rp);
  const rpu = app.querySelector("#sc-redo-plate-unified");
  if (rpu) rpu.onclick = () => redo("plate", rpu, { unified: true });

  box.querySelectorAll("[data-img]").forEach(btn => {
    btn.onclick = () => {
      const id = Number(btn.dataset.img);
      const all = [...(d.cover || [])];
      const item = all.find(x => x.id === id);
      if (!item) return;
      s.sel = id;
      s.selCover = id;
      s.mid = id;
      s.selKind = item.kind;
      if (item.transform) {
        const map = scAdjFromTransform(item.transform);
        if (map) {
          s.adj = Object.assign({}, s.adj || {}, map);
          if (item.transform.plate) s.selPlate = item.transform.plate;
          if (item.transform.text) s.selText = item.transform.text;
          if (item.transform.flavor_dir) s.selFlavor = item.transform.flavor_dir;
          SC_ADJ_KEYS.forEach(sel => {
            if (sel === "#sc-tdx" || sel === "#sc-tdy") return;
            const el = app.querySelector(sel);
            if (el && map[sel] != null) el.value = map[sel];
          });
          scSaveAdjust(tid);
        }
      }
      const stageBox = app.querySelector("#sc-stage");
      if (stageBox) stageBox.classList.add("hidden");
      const adj = app.querySelector("#sc-adjust");
      if (adj) adj.classList.add("hidden");
      const pv = app.querySelector("#sc-preview");
      if (pv) { pv.classList.remove("hidden"); pv.innerHTML = `<img class="sc-img" src="${esc(item.image_url)}">`; }
      const use = app.querySelector("#sc-use");
      if (use) use.disabled = false;
      const rb = app.querySelector("#sc-report");
      if (rb) rb.innerHTML = `<span class="dim">${item.kind === "cover" ? "成品封面" : "场景底图"} · ${esc(item.rel_path)}</span>`;
      box.querySelectorAll("[data-img]").forEach(b => b.classList.toggle("sel", Number(b.dataset.img) === id));
    };
  });
}

function wireScenePane(tid, task, st) {
  const go = app.querySelector("#sc-go");
  if (!go) return;
  // 先放好 task：参考图区块要用 task.product 判断「用商品库主图」按钮
  SCENE_STATE[tid] = SCENE_STATE[tid] || {};
  SCENE_STATE[tid].task = task;
  loadSceneOptions(tid);

  scLoadStoredAdjust(tid);
  scBindAdjust(tid);
  scBindPlateDrag(tid);
  api(`/api/tasks/${tid}/scene/adjust`).then(r => {
    if (scAdoptAdjust(tid, r, true)) scRestoreAdjust(tid);
  }).catch(() => {});
  loadSceneLibrary(tid).then(() => loadSceneHistory(tid));
  loadSceneMaterials(tid);
  const tabBtn = app.querySelector('.tab[data-tab="scene"]');
  if (tabBtn) tabBtn.addEventListener("click", () => {
    loadSceneOptions(tid); loadSceneHistory(tid);
    setTimeout(() => { if (SCENE_STATE[tid] && SCENE_STATE[tid].layers) scApplyTransform(tid); }, 60);
  });

  go.onclick = async () => {
    if (go.dataset.busy === "1") return;
    go.dataset.busy = "1"; go.disabled = true;
    sceneSetStatus(tid, "⏳ 提交中…");
    try {
      const skipText = false;
      const pv = id => { const el = app.querySelector(id); return el ? el.value : ""; };
      const r = await api(`/api/tasks/${tid}/scene/generate`, {
        method: "POST",
        body: JSON.stringify({
          // 场景类型/机位/主体大小/种子由提示词模板固定，不再由页面传入
          kind: SCENE_KIND,
          camera: SCENE_CAMERA,
          tone: pv("#sc-tone") || "",
          preset: pv("#sc-preset") || "studio-white",
          accent: pv("#sc-accent") || "label",
          skip_text: skipText,
          fields: scFields(),
        }),
      });
      toast(skipText ? "🎬 已提交（跳过文字）：只出底图" : "🎬 已提交：① 生场景 → ② 取色 → ③ 叠字");
      watchSceneJob(tid, r.job_id);
    } catch (e) {
      sceneSetStatus(tid, "❌ " + (e.message || e), "bad");
    } finally {
      go.dataset.busy = "0"; go.disabled = false;
    }
  };

  const use = app.querySelector("#sc-use");
  if (use) use.onclick = async () => {
    const s = SCENE_STATE[tid] || {};
    if (!s.mid) return;
    try {
      await api(`/api/tasks/${tid}/scene/use/${s.mid}`, { method: "POST" });
      toast("📌 已设为正式封面（可在「成品」tab 看到）");
      renderTask(tid, true);
    } catch (e) { toast("❌ " + (e.message || e)); }
  };

  resumeSceneJob(tid);
}

function drawPreview(copy, image) {
  const el = document.getElementById("preview");
  if (!el) return;
  el.innerHTML = `<div class="card preview-card">
    <div class="card-img" ${image ? `onclick="openLightbox('${esc(image.image_url)}','','${esc(image.image_path || "")}')"` : ""}><img src="${image ? esc(image.image_url) : ""}" alt=""></div>
    <div class="card-body">
      <div class="title-row">
        <div class="card-title">${copy ? esc(copy.title || "（无标题）") : "（未选正文）"}</div>
        <div class="title-actions">
          ${copy ? `<button class="btn mini" onclick="copyTextFromEl(this)" data-title="${esc(copy.title)}" data-body="${esc(copy.body)}">📋 文案</button>` : ""}
          ${image ? `<button class="btn mini" onclick="copyImageFromEl(this)" data-url="${esc(image.image_url)}">🖼 图片</button>` : ""}
        </div>
      </div>
      <div class="card-text">${copy ? esc(copy.body || "") : "（未选正文）"}</div>
    </div>
  </div>`;
}

// ==========================================================================
// C6 · 文案提示词中心（#/prompts）
//   看：文案链路上每一段提示词的正文 / 用在哪一步 / 产出什么文案 / 有哪些占位符
//   改：就地编辑 → 保存成覆盖（立刻生效，不用重启）；「试填充」用真实任务素材拼一遍
//   还原：一键回到代码里的默认版本
//   提示词正文的默认值就是后端常量，这里不做任何本地副本，永远以 /api/prompts 返回的为准。
// ==========================================================================
let pcPrompts = null;         // 最近一次 /api/prompts 的 prompts 数组
let pcTaskId = null;          // 「试填充」用哪条任务

function pcSpec(key) { return (pcPrompts || []).find(p => p.key === key) || {}; }

function promptCardHTML(p) {
  return `<section class="pc-card ${p.edited ? "edited" : ""}" data-pc-card="${esc(p.key)}">
    <div class="pc-head">
      <div class="pc-title">
        <span class="pc-name">${esc(p.label)}</span>
        <span class="pc-badge ${p.edited ? "on" : ""}" data-pc-badge="${esc(p.key)}">${p.edited ? "已改过" : "用代码默认"}</span>
        <span class="pc-time" data-pc-time="${esc(p.key)}">${p.edited && p.updated_at ? esc(p.updated_at) : ""}</span>
      </div>
      <div class="pc-chars" data-pc-chars="${esc(p.key)}">${p.chars} 字 / ${p.lines} 行</div>
    </div>
    <div class="pc-meta">
      <div><b>用在哪</b>${esc(p.step)}</div>
      <div><b>产出什么文案</b>${esc(p.outputs)}</div>
      ${p.placeholders.length
        ? `<div><b>占位符</b>${p.placeholders.map(x => `<code>${esc(x)}</code>`).join(" ")}
           <span class="pc-ph-hint">这些是后台自动填的，别删——删了不会报错，只是模型收不到那块内容</span></div>`
        : ""}
      ${p.note ? `<div class="pc-note">⚠ ${esc(p.note)}</div>` : ""}
    </div>
    <textarea class="pc-text" data-pc-input="${esc(p.key)}" spellcheck="false">${esc(p.text)}</textarea>
    <div class="pc-missing" data-pc-missing="${esc(p.key)}"></div>
    <div class="pc-actions">
      <button class="btn primary mini" data-pc-save="${esc(p.key)}">💾 保存</button>
      <button class="btn mini" data-pc-preview="${esc(p.key)}">👁 试填充看看</button>
      <button class="btn mini" data-pc-copy="${esc(p.key)}">📋 复制全文</button>
      <button class="btn mini ${p.edited ? "danger" : ""}" data-pc-reset="${esc(p.key)}" ${p.edited ? "" : "disabled"}>↩ 还原默认</button>
      <span class="pc-hint" data-pc-hint="${esc(p.key)}"></span>
    </div>
  </section>`;
}

async function renderPrompts() {
  app.innerHTML = `<div class="empty">加载提示词…</div>`;
  let prompts, tasks, stylesPayload;
  try {
    const [a, b, c] = await Promise.all([
      api("/api/prompts"), api("/api/tasks"),
      api("/api/copy-styles").catch(() => ({ styles: [], active: "" })),
    ]);
    prompts = a.prompts;
    tasks = b;
    stylesPayload = c || { styles: [], active: "" };
  } catch (e) {
    app.innerHTML = `<div class="err">加载失败：${esc(e.message)}</div>`;
    return;
  }
  pcPrompts = prompts;
  if (!pcTaskId || !tasks.some(t => t.id === pcTaskId)) pcTaskId = tasks.length ? tasks[0].id : null;
  const opts = tasks.map(t => `<option value="${t.id}" ${t.id === pcTaskId ? "selected" : ""}>${esc((t.content_id || "") + " · " + (t.name || ""))}</option>`).join("");
  const editedCount = prompts.filter(p => p.edited).length;
  const styles = stylesPayload.styles || [];
  const styleCards = styles.map((s, i) => {
    const rec = !!s.recommended;
    const on = !!s.active;
    return `<label class="cs-card ${rec ? "cs-rec" : ""} ${on ? "on" : ""}" data-cs-id="${esc(s.id)}">
      <input type="radio" name="copy-style" value="${esc(s.id)}" ${on ? "checked" : ""}>
      <div class="cs-body">
        <div class="cs-title-row">
          <span class="cs-label">${esc(s.label)}</span>
          ${rec ? '<span class="cs-badge-rec">⭐ 最推荐</span>' : '<span class="cs-badge-alt">备选</span>'}
          ${on ? '<span class="cs-badge-on">使用中</span>' : ""}
        </div>
        <div class="cs-summary">${esc(s.summary || s.preview || "")}</div>
      </div>
    </label>`;
  }).join("");
  app.innerHTML = `
    <div class="pc-page">
      <div class="pc-top">
        <div>
          <h1 class="page-title">🧩 文案提示词中心</h1>
          <p class="pc-lead">这是「文案创作」这条链路上每一段提示词的唯一入口。<b>看到的就是真正发给模型的那一份</b>：
            改完点保存立刻生效（不用重启服务）；留空或点「还原默认」就回到代码里的原始版本。</p>
        </div>
        <a class="btn" href="#/">← 回任务列表</a>
      </div>
      <div class="cs-panel">
        <div class="cs-head">
          <h2 class="cs-h">文案风格预设</h2>
          <span class="cs-hint">切换后立刻写入「统一风格卡」，下次出稿生效；不自动点发布。</span>
        </div>
        <div class="cs-list">${styleCards || '<div class="empty">暂无可用风格</div>'}</div>
      </div>
      <div class="pc-toolbar">
        <label for="pc-task">「试填充」用这条任务：</label>
        <select id="pc-task">${opts || '<option value="">（还没有任务）</option>'}</select>
        <span class="pc-toolbar-hint">试填充 = 用这条任务的真实素材把占位符填一遍，确认改完还是对的</span>
        <button class="btn mini danger" id="pc-all-reset" ${editedCount ? "" : "disabled"}>↩ 全部还原默认${editedCount ? `（${editedCount}）` : ""}</button>
      </div>
      <div class="pc-list">${prompts.map(promptCardHTML).join("")}</div>
    </div>`;
  wirePromptPage();
}

function wirePromptPage() {
  const sel = app.querySelector("#pc-task");
  if (sel) sel.onchange = () => { pcTaskId = Number(sel.value) || null; };

  app.querySelectorAll('input[name="copy-style"]').forEach(r => {
    r.onchange = async () => {
      if (!r.checked) return;
      const id = r.value;
      try {
        const res = await api("/api/copy-styles/active", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ id }),
        });
        toast(`✅ 已切换为「${res.label || id}」`);
        // 刷新下方 house_style 卡片 + 选中态
        await renderPrompts();
      } catch (e) {
        alert("切换风格失败：" + (e.message || e));
        renderPrompts();
      }
    };
  });

  const allReset = app.querySelector("#pc-all-reset");
  if (allReset) allReset.onclick = async () => {
    const edited = (pcPrompts || []).filter(p => p.edited);
    if (!edited.length) return toast("没有改过的提示词");
    if (!confirm(`把这 ${edited.length} 段改过的提示词全部还原成代码默认？\n\n` +
                 edited.map(p => "· " + p.label).join("\n") + "\n\n改过的内容会丢掉。")) return;
    allReset.disabled = true;
    for (const p of edited) {
      try { await api(`/api/prompts/${p.key}`, { method: "DELETE" }); } catch (e) { /* 单条失败不挡其余 */ }
    }
    toast("已全部还原");
    renderPrompts();
  };

  app.querySelectorAll("[data-pc-input]").forEach(ta => {
    ta.oninput = () => refreshPromptCard(ta.dataset.pcInput, ta.value);
  });
  app.querySelectorAll("[data-pc-save]").forEach(b => b.onclick = () => savePromptCard(b.dataset.pcSave, b));
  app.querySelectorAll("[data-pc-preview]").forEach(b => b.onclick = () => previewPromptCard(b.dataset.pcPreview, b));
  app.querySelectorAll("[data-pc-reset]").forEach(b => b.onclick = () => resetPromptCard(b.dataset.pcReset));
  app.querySelectorAll("[data-pc-copy]").forEach(b => b.onclick = async () => {
    const ta = app.querySelector(`[data-pc-input="${b.dataset.pcCopy}"]`);
    try { await navigator.clipboard.writeText(ta.value); toast("✅ 提示词已复制"); }
    catch (e) { alert("复制失败：" + (e.message || e)); }
  });
  // 打开页面先把「缺占位符」体检跑一遍（存量覆盖可能是之前改坏的）
  (pcPrompts || []).forEach(p => refreshPromptCard(p.key, p.text));
}

// 就地刷新一张卡的：字数 / 缺占位符警告
function refreshPromptCard(key, text) {
  text = text == null ? "" : String(text);
  const chars = app.querySelector(`[data-pc-chars="${key}"]`);
  // 字数按「字符」数（[...text] 走码点），不然 👃🥃🙆 这类 emoji 会按 UTF-16 算成 2 个字，
  // 跟后端 len() 的口径对不上
  if (chars) chars.textContent = `${[...text].length} 字 / ${text.split("\n").length} 行`;
  const box = app.querySelector(`[data-pc-missing="${key}"]`);
  if (!box) return;
  const miss = (pcSpec(key).placeholders || []).filter(x => !text.includes(x));
  box.classList.toggle("warn", miss.length > 0);
  box.innerHTML = miss.length
    ? `⚠ 少了占位符 ${miss.map(x => `<code>${esc(x)}</code>`).join(" ")}——保存不会报错，但实跑时那块内容会缺。`
    : "";
}

function setPromptCardStatus(key, edited, updatedAt) {
  const badge = app.querySelector(`[data-pc-badge="${key}"]`);
  if (badge) {
    badge.textContent = edited ? "已改过" : "用代码默认";
    badge.classList.toggle("on", !!edited);
  }
  const time = app.querySelector(`[data-pc-time="${key}"]`);
  if (time) time.textContent = edited && updatedAt ? updatedAt : "";
  const card = app.querySelector(`[data-pc-card="${key}"]`);
  if (card) card.classList.toggle("edited", !!edited);
  const btn = app.querySelector(`[data-pc-reset="${key}"]`);
  if (btn) {
    btn.disabled = !edited;
    btn.classList.toggle("danger", !!edited);
  }
}

async function savePromptCard(key, btn) {
  const ta = app.querySelector(`[data-pc-input="${key}"]`);
  if (!ta) return;
  const was = btn.textContent;
  btn.disabled = true;
  btn.textContent = "保存中…";
  try {
    const r = await api(`/api/prompts/${key}`, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ body: ta.value }),
    });
    ta.value = r.text;                                  // 后端会归一化（跟默认一样就回默认）
    const spec = pcSpec(key);
    spec.text = r.text; spec.edited = r.saved; spec.chars = r.chars;
    spec.lines = r.text.split("\n").length; spec.updated_at = r.updated_at;
    setPromptCardStatus(key, r.saved, r.updated_at);
    refreshPromptCard(key, r.text);
    const hint = app.querySelector(`[data-pc-hint="${key}"]`);
    if (hint) {
      hint.textContent = r.saved ? "✅ 已生效，下次出稿就用这版" : "已跟默认一致，不留覆盖";
      setTimeout(() => { if (hint.textContent) hint.textContent = ""; }, 4000);
    }
    toast(r.saved ? "✅ 已保存，下次出稿就用这版" : "已恢复为代码默认");
  } catch (e) {
    alert("保存失败：" + (e.message || e));
  } finally {
    btn.disabled = false;
    btn.textContent = was;
  }
}

async function resetPromptCard(key) {
  const spec = pcSpec(key);
  if (!confirm(`把「${spec.label || key}」还原成代码默认？改过的内容会丢掉。`)) return;
  try {
    const r = await api(`/api/prompts/${key}`, { method: "DELETE" });
    const ta = app.querySelector(`[data-pc-input="${key}"]`);
    if (ta) ta.value = r.text;
    spec.text = r.text; spec.edited = false; spec.updated_at = "";
    setPromptCardStatus(key, false, "");
    refreshPromptCard(key, r.text);
    toast("已还原默认");
  } catch (e) {
    alert("还原失败：" + (e.message || e));
  }
}

async function previewPromptCard(key, btn) {
  if (!pcTaskId) return alert("还没有任务可以拿来试填充；提示词正文照样可以看和改。");
  const q = new URLSearchParams({ task_id: pcTaskId });
  if (key === "section_regen") {                        // 这一段要选板块，多问一句
    const sec = window.prompt("按哪个板块试填充？\n可选：title / story / distillery / params / flavor / summary", "title");
    if (!sec) return;
    q.set("section", sec.trim());
    const hint = window.prompt("「本次偏向」写什么？（可留空）", "");
    if (hint == null) return;
    if (hint.trim()) q.set("hint", hint.trim());
  }
  const was = btn.textContent;
  btn.disabled = true;
  btn.textContent = "拼装中…";
  try {
    const j = await api(`/api/prompts/${key}/preview?${q.toString()}`);
    openPromptPreviewModal(key, j);
  } catch (e) {
    alert("试填充失败：" + (e.message || e));
  } finally {
    btn.disabled = false;
    btn.textContent = was;
  }
}

function openPromptPreviewModal(key, j) {
  const spec = pcSpec(key);
  const notes = (j.notes || []).length
    ? `<div class="pc-preview-notes">${j.notes.map(n => "· " + esc(n)).join("<br>")}</div>` : "";
  const m = document.getElementById("modal");
  m.innerHTML = `<div class="lightbox-backdrop" onclick="closeLightbox()"></div>
    <div class="pc-preview" onclick="event.stopPropagation()">
      <button class="lightbox-close" onclick="closeLightbox()">✕</button>
      <div class="lightbox-head">👁 试填充 · ${esc(spec.label || key)}</div>
      <div class="pc-preview-meta">
        用 <b>${esc(j.content_id || "")}</b>${j.name ? "（" + esc(j.name) + "）" : ""} 的真实素材拼的，共 <b>${j.chars}</b> 字 ——
        这就是实跑时发给模型的那一份（没改动的占位符都填上了）。
        ${notes}
      </div>
      <textarea class="pc-preview-text" readonly spellcheck="false">${esc(j.text)}</textarea>
      <div class="pc-preview-actions">
        <button class="btn mini" id="pc-preview-copy">📋 复制全文</button>
        <button class="btn mini" onclick="closeLightbox()">关闭</button>
      </div>
    </div>`;
  m.classList.remove("hidden");
  document.addEventListener("keydown", lightboxEsc);
  m.querySelector("#pc-preview-copy").onclick = async () => {
    try { await navigator.clipboard.writeText(j.text); toast("✅ 已复制全文"); }
    catch (e) { alert("复制失败：" + (e.message || e)); }
  };
}
