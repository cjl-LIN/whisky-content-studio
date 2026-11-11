#!/usr/bin/env node
/**
 * 小红书图文笔记「预填」脚本 —— 把成品填进创作服务平台，**停在发布前，绝不自动提交**。
 *
 * 实现思路对齐 scripts/ktt-create-product.mjs（快团团「按计算价上架」）：
 *   1. CDP 接管一个专用 Chrome：独立 user-data-dir，登录态常驻，人工可看见可接管
 *      （端口 9225，与快团团的 9224 错开，互不干扰）
 *   2. 打开创作服务平台「上传图文」页
 *   3. 未登录就停在登录页等人扫码（可配置等待时长），登录后自动继续
 *   4. 上传图片 → 填标题 → 填正文（话题已含在正文末尾）
 *   5. 填完就返回 {ok:true, ready_for_manual_confirmation:true}，由人工核对后自己点发布
 *   6. 失败自动截图 + 存 DOM 到 data/xhs-debug/，并把阶段写进 status file 供后台轮询
 *
 * 用法：
 *   node scripts/xhs-prefill.mjs --payload <xhs-payload.json>
 *   node scripts/xhs-prefill.mjs --payload <...> --dry-run      # 只校验参数，不开浏览器
 *   node scripts/xhs-prefill.mjs --payload <...> --inspect      # 导出发布页 DOM/截图，用于校准选择器
 */
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { spawn } from 'node:child_process';
import { dirname, resolve } from 'node:path';
import { chromium } from 'playwright';

const PROJECT_ROOT = resolve(dirname(new URL(import.meta.url).pathname), '..');
const PUBLISH_URL = 'https://creator.xiaohongshu.com/publish/publish?source=official&from=menu&target=image';
const LOGIN_URL_PART = '/login';

const payloadPath = readArgument('--payload');
const dryRun = process.argv.includes('--dry-run');
const inspect = process.argv.includes('--inspect');

const payload = JSON.parse(readFileSync(payloadPath, 'utf8'));
const statusFile = payload.status_file || resolve(PROJECT_ROOT, 'data/xhs-status.json');
const debugDir = resolve(PROJECT_ROOT, 'data/xhs-debug');
const port = Number(payload.debug_port || 9225);
const profileDir = payload.profile_dir || resolve(PROJECT_ROOT, 'data/xhs-sync-profile');
const loginWaitMs = Number(payload.login_wait_ms || 300_000);      // 等人扫码最多 5 分钟
const images = (payload.images || []).filter((p) => p && existsSync(p));

function writeStatus(stage, message, extra = {}) {
  const body = { stage, message, pid: process.pid,
                 updated_at: new Date().toISOString().replace('T', ' ').slice(0, 19), ...extra };
  mkdirSync(dirname(statusFile), { recursive: true });
  writeFileSync(statusFile, JSON.stringify(body, null, 2));
  process.stdout.write(`[${stage}] ${message}\n`);
}

function readArgument(name) {
  const index = process.argv.indexOf(name);
  if (index < 0 || !process.argv[index + 1]) throw new Error(`缺少参数 ${name}`);
  return process.argv[index + 1];
}

if (!payload.title) throw new Error('payload.title 为空：先在「文案创作」里保存版本');
if (!images.length) throw new Error('payload.images 为空：先在封面素材里保存一张成品图');

if (dryRun) {
  process.stdout.write(JSON.stringify({
    dry_run: true, title: payload.title, title_len: payload.title.length,
    body_len: (payload.body || '').length, images: images.length, publish_url: PUBLISH_URL,
  }) + '\n');
  process.exit(0);
}

writeStatus('launching', '正在打开小红书创作服务平台…');

const browser = await openHandoffBrowser();
const context = browser.contexts()[0];
let page;

try {
  page = context.pages().find((p) => p.url().includes('creator.xiaohongshu.com')) || context.pages()[0] || await context.newPage();
  await gotoWithRetry(page, PUBLISH_URL, '创作服务平台发布页');
  await waitForPublishPage(page, 25_000);   // SPA 先渲染发布页再异步跳登录，等它定下来再判

  // --- 1. 登录闸门：未登录就停在扫码页等人，登录后自动继续 ---
  if (!await onPublishPage(page)) {
    writeStatus('need_login',
      '需要扫码登录：请在打开的 Chrome 窗口里扫码（登录后会自动继续，最多等 5 分钟）',
      { url: page.url() });
    const deadline = Date.now() + loginWaitMs;
    while (Date.now() < deadline) {
      await page.waitForTimeout(2000);
      if (await onPublishPage(page)) break;
    }
    if (!await onPublishPage(page)) {
      throw new Error('等待扫码登录超时（5 分钟）。登录态会保留，重新点一次「预填」即可。');
    }
    writeStatus('logged_in', '登录成功，正在进入发布页…');
    if (!page.url().includes('/publish')) await gotoWithRetry(page, PUBLISH_URL, '创作服务平台发布页');
    await page.waitForTimeout(1500);
  }

  if (inspect) {
    mkdirSync(debugDir, { recursive: true });
    const stamp = Date.now();
    writeFileSync(resolve(debugDir, `publish-dom-${stamp}.html`), await page.content(), 'utf8');
    await page.screenshot({ path: resolve(debugDir, `publish-${stamp}.png`), fullPage: true }).catch(() => {});
    writeStatus('inspected', '已导出发布页 DOM/截图到 data/xhs-debug/（用于校准选择器）', { url: page.url() });
    process.stdout.write(JSON.stringify({ ok: true, inspect: true, debug_dir: debugDir, url: page.url() }) + '\n');
    process.exit(0);
  }

  // --- 2. 上传图片（上传控件是隐藏的 input.upload-input，不能按“可见”来找） ---
  writeStatus('uploading', `正在上传 ${images.length} 张图片…`);
  const fileInput = page.locator('input[type=file]').first();
  if (!await fileInput.count()) {
    await dumpDebug(page, 'missing-file-input');
    throw new Error('未找到图片上传控件（input[type=file]）。可加 --inspect 导出 DOM 后校准选择器。');
  }
  await fileInput.setInputFiles(images);

  // 图片传完平台才渲染标题/正文编辑器（Tiptap），等标题框出现即代表编辑区就绪
  const titleBox = await firstVisible(page, [
    'input[placeholder*="填写标题"]',
    'input[placeholder*="标题"]',
    '.title-input input',
  ], 90_000, '标题输入框');
  await dismissTips(page);

  // --- 3. 填标题（平台上限 20 字，后台已按 HOUSE-STYLE 卡过） ---
  writeStatus('filling', '正在填标题…');
  await titleBox.click();
  await titleBox.fill('');
  await titleBox.fill(payload.title);

  // --- 4. 填正文（只填纯正文，话题留到下一步做成平台「真标签」） ---
  writeStatus('filling', '正在填正文…');
  const bodyBox = await firstVisible(page, [
    'div.tiptap[contenteditable="true"]',
    'div.ProseMirror[contenteditable="true"]',
    'div[contenteditable="true"]',
    'textarea[placeholder*="正文"]',
  ], 30_000, '正文输入框');
  const isEditable = (await bodyBox.getAttribute('contenteditable')) === 'true';
  await bodyBox.click();
  if (isEditable) {
    await page.keyboard.press('Control+A');
    await page.keyboard.press('Meta+A');
    await page.keyboard.press('Backspace');
    // 正文很长，用 insertText 一次性写入，避免逐字符输入触发联想弹层
    await page.keyboard.insertText(payload.body_text || payload.body || '');
    await page.keyboard.press('Enter');
    await page.keyboard.press('Enter');
  } else {
    await bodyBox.fill(payload.body_text || payload.body || '');
  }

  // --- 5. 话题逐个做成平台真标签：光标拉文末 → 输入 # 触发联想 → 回车选第一个 ---
  const topicResult = isEditable
    ? await insertTopics(page, payload.tags || [], bodyBox)
    : { ok: [], failed: payload.tags || [], skipped: '正文非富文本编辑器，话题只能留作纯文本' };

  await page.keyboard.press('Escape');          // 关掉可能残留的联想层

  // --- 6. 内容设置：合集 / 内容类型声明 / 原创声明 ---
  let settingsResult = null;
  if (payload.collection || payload.content_type || payload.original) {
    writeStatus('settings', '正在设置内容设置（合集 / 声明）…');
    settingsResult = await applyContentSettings(page, payload);
  }

  // --- 7. 定时发布（可选）：打开开关 → 日历选日期 → 时/分滚动列选时间 ---
  let scheduleResult = null;
  if (payload.schedule) {
    writeStatus('scheduling', `正在设置定时发布 ${payload.schedule}…`);
    scheduleResult = await setSchedule(page, payload.schedule);
  }

  // 回读一遍，确认标题/正文真的进去了（填失败要报错，不能假装成功）
  const titleOk = ((await titleBox.inputValue().catch(() => '')) || '').includes(payload.title.slice(0, 6));
  const bodyText = ((await bodyBox.innerText().catch(() => '')) || '').trim();
  const bodyLen = bodyText.length;
  const topicsInEditor = await countTopicNodes(page);
  await page.waitForTimeout(500);

  const topicsOk = topicResult.ok.length;
  const topicsFailed = topicResult.failed.length;
  const scheduleOk = !scheduleResult || scheduleResult.ok;
  const st = settingsResult || {};
  const stOk = (!st.collection || st.collection.ok) && (!st.content_type || st.content_type.ok) && (!st.original || st.original.ok);
  const allOk = titleOk && bodyLen > 0 && topicsFailed === 0 && scheduleOk && stOk;
  const summary = {
    ok: allOk,
    ready_for_manual_confirmation: true,
    title: payload.title,
    title_len: payload.title.length,
    body_text_len: (payload.body_text || '').length,
    topics_total: (payload.tags || []).length,
    topics_ok: topicsOk,
    topics_failed: topicResult.failed,
    topics_in_editor: topicsInEditor,
    images: images.length,
    title_verified: titleOk,
    body_chars_online: bodyLen,
    schedule: scheduleResult || '（未设定时发布）',
    settings: settingsResult || '（未设内容设置）',
    note: '已在浏览器里填好，请人工核对封面与排版后自己点「发布」；本脚本不会提交。',
  };
  const detail = `标题${titleOk ? ' OK' : '没进去'} · 正文在线 ${bodyLen} 字 · 话题 ${topicsOk}/${(payload.tags || []).length} 个成了真标签`
    + (scheduleResult ? ` · 定时 ${scheduleResult.got || '未设置'}` : '')
    + (st.collection && st.collection.ok ? ` · 合集 ${st.collection.want}` : '')
    + (st.content_type && st.content_type.ok ? ` · 声明「${st.content_type.want}」` : '')
    + (((st.popover_closed === false) || (scheduleResult && scheduleResult.popover_closed === false))
        ? ' · ⚠️ 平台浮层没关掉，请手动点一下空白处' : '');
  const problems = [];
  if (topicsFailed) problems.push(`没成的话题：${topicResult.failed.join('、')}`);
  if (scheduleResult && !scheduleResult.ok) problems.push(`定时时间没落到 ${scheduleResult.want}（现在是 ${scheduleResult.got}）`);
  if (st.collection && !st.collection.ok) problems.push(`合集没选上`);
  if (st.content_type && !st.content_type.ok) problems.push(`内容类型声明没选上`);
  if (st.original && !st.original.ok) problems.push(`原创声明没打开`);
  (st.notes || []).forEach((n) => problems.push(n));
  writeStatus(allOk ? 'ready' : 'warn',
    allOk ? `已填好（${detail}），请在浏览器里核对后自己点「${scheduleResult ? '定时发布' : '发布'}」`
          : `${detail}${problems.length ? `；${problems.join('；')}` : ''}，请人工看一眼`,
    summary);
  process.stdout.write(JSON.stringify(summary) + '\n');
} catch (error) {
  await dumpDebug(page, 'prefill-failed');
  writeStatus('error', error.message);
  throw error;
} finally {
  await browser.close().catch(() => {});   // 只断开 CDP 连接，人工那个 Chrome 窗口保持打开
}

// --------------------------------------------------------------------------
// 浏览器交接：沿用快团团那套（连接已有调试端口，连不上就带独立 profile 拉起 Chrome）
// --------------------------------------------------------------------------
async function openHandoffBrowser() {
  const endpoint = `http://127.0.0.1:${port}`;
  try {
    return await chromium.connectOverCDP(endpoint);
  } catch { /* 端口没起，下面拉起 Chrome */ }
  const chromePath = '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome';
  if (!existsSync(chromePath)) throw new Error('未找到 Google Chrome，请先安装（脚本用真实 Chrome 承载登录态）');
  const chrome = spawn(chromePath, [
    `--remote-debugging-port=${port}`,
    `--user-data-dir=${profileDir}`,
    '--no-first-run',
    '--no-default-browser-check',
    PUBLISH_URL,
  ], { detached: true, stdio: 'ignore' });
  chrome.unref();
  const deadline = Date.now() + 30_000;
  while (Date.now() < deadline) {
    try {
      return await chromium.connectOverCDP(endpoint);
    } catch {
      await new Promise((r) => setTimeout(r, 500));
    }
  }
  throw new Error('无法启动小红书交接浏览器（Chrome 调试端口未就绪）');
}

/** 是否已进入发布页：URL 在 /publish，且上传控件存在。
 *  注意上传控件是隐藏的 input.upload-input，**不能按可见性判断**。 */
async function onPublishPage(page) {
  if (page.url().includes(LOGIN_URL_PART)) return false;
  if (!page.url().includes('/publish')) return false;
  return (await page.locator('input[type=file]').count().catch(() => 0)) > 0;
}

/** 等发布页 / 登录页定下来（SPA 会先渲染发布页再异步跳登录，不能只看第一次的 URL） */
async function waitForPublishPage(page, timeout) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    if (await onPublishPage(page)) return true;
    if (page.url().includes(LOGIN_URL_PART)) return false;
    await page.waitForTimeout(500);
  }
  return onPublishPage(page);
}

/**
 * 收起平台浮层（日期选择器 / 合集下拉 / 内容类型下拉）。
 * **Escape 对这些浮层无效**（实测：按了还是开着），得点页面上的非交互文字（标题区）才会关。
 * 关不掉就一直换目标试，最后兜底点左上角空白。
 */
async function dismissPopovers(page) {
  const stillOpen = async () =>
    (await page.locator('.d-datepicker-body').first().isVisible().catch(() => false))
    || (await page.locator('.collection-plugin-popover').first().isVisible().catch(() => false))
    || (await page.locator('.d-modal-mask').first().isVisible().catch(() => false));
  if (!(await stillOpen())) return true;
  for (const label of ['更多设置', '关联活动', '添加组件', '内容设置', '图片编辑']) {
    if (!(await stillOpen())) return true;
    const t = page.getByText(label, { exact: true }).first();
    if (!(await t.count())) continue;
    await t.click({ force: true }).catch(() => {});
    await page.waitForTimeout(500);
  }
  if (await stillOpen()) {
    await page.mouse.click(4, 4).catch(() => {});
    await page.waitForTimeout(400);
  }
  return !(await stillOpen());
}

/**
 * 把话题做成平台「真标签」（而不是纯文本）：
 *   把光标显式移到文末 → 输入 `#` 触发话题联想（tippy 浮层 #creator-editor-topic-container）
 *   → 继续输入标签名，浮层过滤后第一个默认 is-selected → 回车即选中，编辑器把它转成
 *   <a class="tiptap-topic" data-topic="…"> 节点。
 * 每个标签前都要重新点一次编辑器把光标拉回文末：话题节点之后光标位置容易失效，
 * `#` 就不再触发联想（实测 9 个只成 1 个，就是这个原因）。
 */
async function insertTopics(page, tags, bodyBox) {
  const ok = [], failed = [];
  const box = page.locator('#creator-editor-topic-container');
  const selectedName = async () =>
    ((await box.locator('.item.is-selected .name').first().innerText().catch(() => '')) || '')
      .replace(/^#/, '').trim();

  for (const raw of tags) {
    const tag = String(raw || '').replace(/^#+/, '').trim();
    if (!tag) continue;
    const before = await countTopicNodes(page);
    let typed = 0;
    try {
      await caretToEnd(page, bodyBox);                        // 光标精确拉到文末
      if (!ok.length && !failed.length) await page.keyboard.press('Enter');   // 话题另起一段
      await page.keyboard.type('#', { delay: 60 }); typed++;
      await box.waitFor({ state: 'visible', timeout: 5000 });
      await page.keyboard.type(tag, { delay: 45 }); typed += tag.length;

      // 顺手把平台给的真实候选（带浏览量）记下来，供工作台「拉取小红书标签」
      // 必须等浮层里「选中的正是这个标签」再回车；按早了浮层还在过滤，回车会变成换行
      let ready = false;
      for (let i = 0; i < 12 && !ready; i++) {
        await page.waitForTimeout(250);
        if (!await box.isVisible().catch(() => false)) continue;
        ready = (await selectedName()).toLowerCase() === tag.toLowerCase();
      }
      if (ready) {
        await page.keyboard.press('Enter');
      } else {
        const exact = box.locator('.item').filter({ hasText: `#${tag}` }).first();
        if (await exact.count().catch(() => 0)) await exact.click();
        else throw new Error('联想列表里没有这个标签');
      }
      await page.waitForTimeout(400);
      if (await countTopicNodes(page) > before) {
        ok.push(tag);
      } else {
        failed.push(tag);
        for (let i = 0; i < typed; i++) await page.keyboard.press('Backspace').catch(() => {});
      }
      await page.keyboard.type(' ', { delay: 30 });
    } catch (error) {
      failed.push(tag);
      await page.keyboard.press('Escape').catch(() => {});
      for (let i = 0; i < typed; i++) await page.keyboard.press('Backspace').catch(() => {});
      await page.keyboard.type(`#${tag} `, { delay: 30 });     // 退回纯文本，别让内容缺一块
      writeStatus('filling', `话题「${tag}」没做成真标签（${error.message.slice(0, 40)}），已退回纯文本`, {});
    }
  }
  return { ok, failed };
}

/**
 * 把光标精确放到正文编辑器末尾。
 * 不能用 `click()` + `Meta+ArrowDown`：click 会把光标点进正文中间，
 * 而这个编辑器里 Cmd+↓ 只走到段尾，话题最后被插进末尾那段正文里（实测踩过）。
 */
async function caretToEnd(page, bodyBox) {
  await bodyBox.evaluate((ed) => {
    ed.focus();
    const range = document.createRange();
    range.selectNodeContents(ed);
    range.collapse(false);                 // collapse 到末尾 = 文档末尾
    const sel = window.getSelection();
    sel.removeAllRanges();
    sel.addRange(range);
  });
}

/**
 * 内容设置：加入合集 / 内容类型声明 / 原创声明。
 *  - 合集：点「选择合集」→ tippy 浮层 .collection-plugin-popover 里点同名项（找不到就点第一项并记警告）
 *  - 内容类型声明：点 .d-select → 点 .d-option-name 里同名项（单选）
 *  - 原创声明：点开关**本身就会打开声明**（弹窗只是权益说明）；弹窗里的
 *    「我已阅读并同意《原创声明须知》」要勾上，再点「声明原创」
 * 原创声明默认关闭：它是对外主张著作权，且有「滥用声明会被驳回处置」的条款，只按用户显式选择来开。
 */
async function applyContentSettings(page, payload) {
  const out = { collection: null, content_type: null, original: null, notes: [] };

  if (payload.collection) {
    try {
      await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
      await page.getByText('选择合集', { exact: true }).first().click();
      const pop = page.locator('.collection-plugin-popover').first();
      await pop.waitFor({ state: 'visible', timeout: 6000 });
      const items = pop.locator('[class*=item], li, [class*=option]').filter({ hasText: /\S/ });
      const want = String(payload.collection).trim();
      let target = null, seen = [];
      for (let i = 0; i < await items.count(); i++) {
        const t = ((await items.nth(i).innerText().catch(() => '')) || '').trim();
        if (!t || /创建合集/.test(t) || seen.includes(t)) continue;
        seen.push(t);
        if (t === want) { target = items.nth(i); break; }
      }
      if (!target && seen.length) {
        out.notes.push(`合集里没有「${want}」，可选：${seen.join('、')}`);
        await page.keyboard.press('Escape');
        out.collection = { want, ok: false, seen };
      } else {
        await target.click();
        await page.waitForTimeout(500);
        out.collection = { want, ok: true, got: want };
        out.note_collection = want;
      }
      await page.keyboard.press('Escape').catch(() => {});
      await page.waitForTimeout(300);
    } catch (error) {
      out.notes.push(`加入合集失败：${error.message.slice(0, 50)}`);
      out.collection = { want: payload.collection, ok: false };
    }
  }

  if (payload.content_type) {
    try {
      const sel = page.locator('.d-select').filter({ hasText: '添加内容类型声明' }).first();
      await sel.click();
      await page.waitForTimeout(900);
      const opt = page.locator('.d-option-name').filter({ hasText: payload.content_type }).first();
      if (await opt.count()) {
        await opt.click();
        await page.waitForTimeout(500);
        out.content_type = { want: payload.content_type, ok: true };
      } else {
        out.content_type = { want: payload.content_type, ok: false };
        out.notes.push(`内容类型声明里没有「${payload.content_type}」`);
        await page.keyboard.press('Escape');
      }
      await page.keyboard.press('Escape').catch(() => {});
      await page.waitForTimeout(300);
    } catch (error) {
      out.content_type = { want: payload.content_type, ok: false };
      out.notes.push(`内容类型声明失败：${error.message.slice(0, 50)}`);
    }
  }

  if (payload.original) {
    try {
      const row = page.locator('.custom-switch-wrapper').filter({ hasText: '原创声明' }).first();
      const cb = row.locator('input[type=checkbox]');
      if (!(await cb.isChecked().catch(() => false))) {
        await row.locator('.custom-switch-switch').first().click({ force: true });
        await page.waitForTimeout(1200);
      }
      // 权益弹窗：勾须知 + 点「声明原创」（没有弹窗说明之前已同意过）
      const modal = page.locator('.d-modal').filter({ hasText: '声明原创' }).first();
      if (await modal.isVisible().catch(() => false)) {
        out.original_modal = true;
        // 真实的 input[type=checkbox] 在视口外根本点不动；
        // 能点的是外层样式代理 div.d-checkbox-main-label（实测踩过）
        const rawBox = modal.locator('input[type=checkbox]').first();
        const agree = modal.locator('.d-checkbox-main-label').first();
        const isChecked = async () => rawBox.isChecked().catch(() => false);
        if (!(await isChecked())) {
          if (await agree.count()) await agree.click({ force: true }).catch(() => {});
          if (!(await isChecked())) await rawBox.check({ force: true }).catch(() => {});
          await page.waitForTimeout(500);
        }
        const confirm = modal.locator('button').filter({ hasText: '声明原创' }).first();
        const enabled = (await confirm.count()) > 0 && !(await confirm.isDisabled().catch(() => true));
        out.original_agree = await isChecked();
        out.original_confirm_enabled = enabled;
        if (enabled) {
          await confirm.click({ force: true }).catch(() => {});
          await page.waitForTimeout(1000);
          out.original_modal_closed = !(await modal.isVisible().catch(() => false));
        } else {
          out.notes.push('「声明原创」按钮没变成可点（须知可能没勾上）');
        }
      }
      out.original = { ok: await cb.isChecked().catch(() => false) };
    } catch (error) {
      out.original = { ok: false, error: error.message.slice(0, 50) };
    }
  }
  await page.keyboard.press('Escape').catch(() => {});
  out.popover_closed = await dismissPopovers(page);
  return out;
}

/**
 * 定时发布：打开开关 → 打开日期时间选择器 → 翻到目标月 → 点日期 → 时/分滚动列各选一项。
 * 平台用 d- 设计系统：日历容器 .d-datepicker-body，日期格 .d-datepicker-cell（不可选的带 disabled），
 * 时/分两列是 .d-timepicker-timebar 里的 .d-timepicker-time（选中项带 active，列 overflow-y:auto）。
 * 点目标项时 Playwright 会自动把滚动列滚到那一项，不用手动改 scrollTop。
 */
async function setSchedule(page, when) {
  const m = /^(\d{4})-(\d{1,2})-(\d{1,2})[ T](\d{1,2}):(\d{2})$/.exec(String(when).trim());
  if (!m) throw new Error(`定时发布时间格式不对：${when}（应为 YYYY-MM-DD HH:MM）`);
  const [year, month, day, hour, minute] = m.slice(1).map(Number);
  const want = `${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')} `
             + `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`;

  // 1) 打开开关（已经是开的就别点，否则会关掉）
  const cb = page.locator('.post-time-switch-container input[type=checkbox]').first();
  if (!(await cb.isChecked().catch(() => false))) {
    await page.locator('.post-time-switch-container .custom-switch-switch').first().click();
    await page.waitForTimeout(900);
  }

  // 2) 找到时间输入框并打开选择器
  const inputs = page.locator('input.d-text');
  let dtInput = null;
  for (let i = 0; i < await inputs.count(); i++) {
    const v = await inputs.nth(i).inputValue().catch(() => '');
    if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/.test(v)) { dtInput = inputs.nth(i); break; }
  }
  if (!dtInput) throw new Error('没找到定时发布的时间输入框');
  await dtInput.click();
  await page.locator('.d-datepicker-body').first().waitFor({ state: 'visible', timeout: 8000 });

  // 3) 翻到目标月（上一月/下一月按钮各点一次认出来，别靠图标顺序猜）
  const monthIdx = async () => {
    const t = await page.locator('.d-datepicker-selector').first().innerText().catch(() => '');
    const y = Number((/(\d{4})\s*年/.exec(t) || [])[1] || 0);
    const mo = Number((/(\d{1,2})\s*月/.exec(t) || [])[1] || 0);
    return y * 12 + (mo - 1);
  };
  const icons = page.locator('.d-datepicker-header .d-icon');
  const nav = { prev: null, next: null };
  for (let i = 0; i < await icons.count() && (nav.prev === null || nav.next === null); i++) {
    const before = await monthIdx();
    await icons.nth(i).click();
    await page.waitForTimeout(280);
    const after = await monthIdx();
    if (after === before - 1 && nav.prev === null) nav.prev = i;
    if (after === before + 1 && nav.next === null) nav.next = i;
  }
  if (nav.prev === null || nav.next === null) throw new Error('没认出日历的上一月/下一月按钮');

  const target = year * 12 + (month - 1);
  for (let i = 0; i < 60 && (await monthIdx()) !== target; i++) {
    await icons.nth((await monthIdx()) < target ? nav.next : nav.prev).click();
    await page.waitForTimeout(260);
  }
  if ((await monthIdx()) !== target) throw new Error(`没能把日历翻到 ${year}-${month}`);

  // 4) 点日期（同一数字会在相邻月重复出现，跳过 disabled 的那些）
  const cells = page.locator('.d-datepicker-cell');
  let picked = null;
  for (let i = 0; i < await cells.count(); i++) {
    const c = cells.nth(i);
    if ((((await c.innerText().catch(() => '')) || '').trim()) !== String(day)) continue;
    if (/\bdisabled\b/.test((await c.getAttribute('class')) || '')) continue;
    if (await c.isVisible().catch(() => false)) { picked = c; break; }
  }
  if (!picked) {
    throw new Error(`${year}-${month}-${day} 在日历里选不了（平台只允许提前一段时间的定时发布）`);
  }
  await picked.click();
  await page.waitForTimeout(500);

  // 5) 时 / 分滚动列各选一项（点击会自动滚到该项）
  const bars = page.locator('.d-timepicker-timebar');
  const pickTime = async (barIdx, value) => {
    const items = bars.nth(barIdx).locator('.d-timepicker-time');
    const want2 = String(value).padStart(2, '0');
    for (let i = 0; i < await items.count(); i++) {
      const head = ((((await items.nth(i).innerText().catch(() => '')) || '').trim().split('\n')[0]) || '').trim();
      if (head === want2) {
        await items.nth(i).click();
        await page.waitForTimeout(320);
        return true;
      }
    }
    return false;
  };
  const hourOk = await pickTime(0, hour);
  const minuteOk = await pickTime(1, minute);

  const got = ((await dtInput.inputValue().catch(() => '')) || '').trim();
  // 选完分列后选择器常常自动收起，选中态就读不到了 —— 重新打开一次再读，才算硬证据
  if (!(await page.locator('.d-datepicker-body').first().isVisible().catch(() => false))) {
    await dtInput.click().catch(() => {});
    await page.locator('.d-datepicker-body').first().waitFor({ state: 'visible', timeout: 6000 }).catch(() => {});
    await page.waitForTimeout(400);
  }
  const marks = await page.evaluate(() => {
    const picked = document.querySelector('.d-datepicker-cell.picked');
    const bars = [...document.querySelectorAll('.d-timepicker-timebar')];
    const active = bars.map((bar) => {
      const a = bar.querySelector('.d-timepicker-time.active');
      return a ? (a.innerText || '').trim().split('\n')[0].trim() : '';
    });
    return { day: picked ? (picked.innerText || '').trim() : '', hour: active[0] || '', minute: active[1] || '' };
  });
  await page.keyboard.press('Escape').catch(() => {});
  const closed = await dismissPopovers(page);          // Escape 关不掉这个选择器，得点空白/标题区
  await page.waitForTimeout(300);

  const marksOk = marks.day === String(day)
    && marks.hour === String(hour).padStart(2, '0')
    && marks.minute === String(minute).padStart(2, '0');
  return { want, got, ok: got === want && marksOk, hourOk, minuteOk, marks, marks_ok: marksOk,
           popover_closed: closed };
}

/** 编辑器里已转成话题节点的个数：真标签是 <a class="tiptap-topic" data-topic="…"> */
async function countTopicNodes(page) {
  return page.evaluate(() => document.querySelectorAll('a.tiptap-topic').length).catch(() => 0);
}

/** 关掉平台自己的提示浮层（例如「图片可以编辑啦」），它会挡住标题框 */
async function dismissTips(page) {
  for (const text of ['我知道了', '知道了', '不再提示']) {
    const btn = page.getByText(text, { exact: true });
    const count = await btn.count().catch(() => 0);
    for (let i = 0; i < count; i++) {
      if (await btn.nth(i).isVisible().catch(() => false)) {
        await btn.nth(i).click().catch(() => {});
        await page.waitForTimeout(400);
        return;
      }
    }
  }
  await page.keyboard.press('Escape').catch(() => {});
}

async function firstVisible(page, selectors, timeout, label) {
  const deadline = Date.now() + timeout;
  while (Date.now() < deadline) {
    for (const selector of selectors) {
      const locator = page.locator(selector);
      const count = await locator.count().catch(() => 0);
      for (let i = 0; i < count; i++) {
        if (await locator.nth(i).isVisible().catch(() => false)) return locator.nth(i);
      }
    }
    await page.waitForTimeout(400);
  }
  await dumpDebug(page, `missing-${label.replace(/[^\w一-龥]/g, '')}`);
  throw new Error(`未找到${label}（试过：${selectors.join(' / ')}）。可加 --inspect 导出 DOM 后校准选择器。`);
}


async function dumpDebug(page, tag) {
  if (!page) return;
  try {
    mkdirSync(debugDir, { recursive: true });
    const stamp = Date.now();
    await page.screenshot({ path: resolve(debugDir, `${tag}-${stamp}.png`), fullPage: true });
    writeFileSync(resolve(debugDir, `${tag}-${stamp}.html`), await page.content(), 'utf8');
  } catch { /* 调试信息拿不到就算了，别盖掉原始报错 */ }
}

async function gotoWithRetry(page, url, label) {
  let lastError;
  for (let attempt = 1; attempt <= 3; attempt++) {
    try {
      await page.goto(url, { waitUntil: 'domcontentloaded', timeout: 30_000 });
      return;
    } catch (error) {
      lastError = error;
      if (page.isClosed()) throw new Error(`${label}加载时浏览器页面被关闭`);
      if (attempt < 3) await page.waitForTimeout(1500);
    }
  }
  throw new Error(`${label}连续 3 次加载失败：${lastError.message}`);
}
