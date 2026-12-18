// 第三个成片形态（series）UI 接线守卫（2026-11-15 重构版）
//
// 背景演进：
//   ① 最初「剧集深度解说」是作为「解说类型」第 5 档上线的（series_deep）；
//   ② 用户指出它应当是**与「现有解说」「重构叙事二创」并列的第三种成片形态**，
//      藏在解说类型里名不副实（剪辑层当时没有任何 series 分支，画面与 standard 同款）；
//   ③ 后改为「剪辑模板」第三项（template=series）：剪辑层走知识卡隔断，
//      文案层由 comGetOptions 映射成 commentary_type=series_deep，
//      选中该模板时「解说类型」整组灰化（沿用既有 .is-disabled 约定）。
//
// 本守卫锁四件事，任一处被改坏都会让「选了却跑不对/跑不起来」：
//   A. 剪辑模板必须有第三项，且 HTML radio 与 JS options 一致；
//   B. 解说类型必须回归 4 档，不得残留 series_deep（否则双入口 + 半套形态）；
//   C. comGetOptions 的映射必须存在（template=series → commentary_type=series_deep）；
//   D. 灰化必须走现成机制（.is-disabled），且 comHlSource 也跟着 series 禁用。
//
// 读真源码（web/index.html、web/app.js、server/app.py），不测副本、不依赖 /tmp。
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = join(dirname(fileURLToPath(import.meta.url)), '..', '..');
const html = readFileSync(join(repoRoot, 'web', 'index.html'), 'utf8');
const appJs = readFileSync(join(repoRoot, 'web', 'app.js'), 'utf8');
const serverPy = readFileSync(join(repoRoot, 'server', 'app.py'), 'utf8');

let n = 0;
const ok = (cond, msg) => { assert.ok(cond, msg); n += 1; };

// ---------- A. 剪辑模板 4 档 ----------
// 2026-11-24：用户先后要求加「单场景精讲(thesis)」、删「抖音合规(douyin)」，
// 现为 4 档 series→standard→thesis→reconstruct。守卫跟着代码语义更新，不放宽其它约束。
// 2026-11-27：reconstruct 槽位换义为「一集多观点·跨集混剪」（旧「知识卡隔断+剧情重排」废弃），
// value 不变；新增「观点数量」控件（默认 5、范围 2-10，仅该模板显隐）并随请求下发 viewpoint_count。
const tplStart = html.indexOf('id="comTemplateRow"');
ok(tplStart > 0, 'index.html 里找不到 comTemplateRow（剪辑模板行）');
const tplBlock = html.slice(tplStart, tplStart + 3000);
const tplRadio = [...tplBlock.matchAll(/name="comTemplate" value="([a-z]+)"/g)].map((m) => m[1]);
ok(JSON.stringify(tplRadio) === JSON.stringify(['series', 'standard', 'thesis', 'reconstruct']),
  `剪辑模板应为 4 档且顺序为 series→standard→thesis→reconstruct，实际 ${JSON.stringify(tplRadio)}`);

const TPL_LABEL = [
  ['series', '剧集深度解说(哔哩)'],
  ['standard', '抖音授权剧'],
  ['thesis', '单场景精讲(抖音)'],
  ['reconstruct', '重构叙事二创'],
];
const escRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
for (const [val, label] of TPL_LABEL) {
  ok(new RegExp(`value="${val}"[^>]*><span><b>${escRe(label)}</b>`).test(tplBlock),
    `剪辑模板 ${val} 的可见文案被改动或丢失（期望「${label}」）`);
}

// 2026-11-27：reconstruct 换义守卫——新含义必须落在 radio 的 title 上，旧文案不得回潮。
const reconLabel = tplBlock.match(/<label[^>]*title="([^"]*)"[^>]*>[\s\S]{0,120}?name="comTemplate" value="reconstruct"/);
ok(!!reconLabel && /跨集混剪/.test(reconLabel[1]),
  'reconstruct 的 title 未体现「跨集混剪」新含义');
ok(!/原创信息卡隔断\+剧情重排/.test(tplBlock),
  'index.html 的模板区仍残留旧文案「原创信息卡隔断+剧情重排」');

// 「观点数量」控件：默认 5、范围 2-10，且已接线到下发与显隐逻辑。
const vcInput = (html.match(/<input[^>]*id="comViewpointCount"[^>]*>/) || [])[0];
ok(!!vcInput, 'index.html 缺少 #comViewpointCount 观点数量输入框');
// 2026-12-02：用户要求框里不再预填数字、只留占位文字「输入观点数量」。
// 因此这里不再死要求 value="5"，改为「显式 5 或 占位文字」二选一，
// 同时把默认值 5 与范围 2-10 锁到 JS 兜底上（空值/越界值都不该下发非法数）。
ok(/min="2"/.test(vcInput) && /max="10"/.test(vcInput),
  '观点数量范围应为 2-10');
ok(/value="5"/.test(vcInput) || /placeholder="输入观点数量"/.test(vcInput),
  '观点数量既没有默认值 5、也没有占位文字 —— 用户会看到空框不知道填什么');
ok(/Number\.isFinite\(raw\)\s*\?\s*Math\.min\(10,\s*Math\.max\(2,\s*raw\)\)\s*:\s*5/.test(appJs),
  'app.js 里观点数量的范围兜底/默认 5 被改动（空值与越界值都不该原样下发）');
ok(/viewpoint_count/.test(appJs) && /comViewpointCountRow/.test(appJs),
  'app.js 未接线 viewpoint_count 下发或显隐逻辑');

// JS 下拉源必须与 HTML radio 一致，否则下拉里看不到 / 选了发错值。
// 🔴 2026-11-24 修正：旧守卫用全局 `['val','...']` 匹配，命中的其实是别处的
//    ['series','douyin'](includes) 与 ['standard','enhance'](SR 模式)，是假通过；
//    thesis/reconstruct 因选项带第 3 个悬停提示元素而匹配不到。改为先切出
//    comTemplate 的 options 块，再逐项核对，并锁住顺序。
const defStart = appJs.indexOf('comTemplate: {');
ok(defStart > 0, 'app.js 里找不到 COM_SELECT_DEFS.comTemplate');
const defBlock = appJs.slice(defStart, appJs.indexOf('comHlSource: {', defStart));
ok(!/原创信息卡隔断\+剧情重排/.test(defBlock),
  'COM_SELECT_DEFS.comTemplate 仍残留旧描述「原创信息卡隔断+剧情重排」');
for (const [val] of TPL_LABEL) {
  ok(new RegExp(`\\['${val}',\\s*'[^']+'\\s*(?:,[^\\]]*)?\\]`).test(defBlock),
    `COM_SELECT_DEFS.comTemplate.options 缺少 ${val} 项（下拉与 radio 不一致会静默发错值）`);
}
const jsTplVals = [...defBlock.matchAll(/\['([a-z]+)',\s*'/g)].map((m) => m[1]);
ok(JSON.stringify(jsTplVals) === JSON.stringify(tplRadio),
  `comTemplate options 顺序与 HTML radio 不一致：js=${JSON.stringify(jsTplVals)} html=${JSON.stringify(tplRadio)}`);

// ---------- B. 解说类型回归 4 档、无 series_deep ----------
const typeStart = html.indexOf('id="comTypePanel"');
ok(typeStart > 0, 'index.html 里找不到 comTypePanel（解说类型下拉）');
const typeBlock = html.slice(typeStart, typeStart + 3000);

const LEGACY = [
  ['deep_hl', '高光·精讲'],
  ['normal_hl', '高光·简述'],
  ['full_normal', '全片·简述'],
  ['full_deep', '全片·精讲'],
  // 2026-11-18 用户要求改口径：原「高光处叠加深度解说 / 高光部分普通解说 /
  // 全片普通解说 / 全片深入解说」与「解说方式」的「影视深度」字面撞车，
  // 改为「讲哪部分 × 讲解深度」的组合写法。取值 deep_hl 等**一个没动**，
  // 只是可见文案变了，所以这里锁的是新文案。
];
for (const [val, label] of LEGACY) {
  ok(new RegExp(`data-value="${val}"[^>]*>${label}</button>`).test(typeBlock),
    `旧档位 ${val} 的 option 文案被改动或丢失（前两族零改动）`);
  ok(new RegExp(`name="comType" value="${val}"`).test(typeBlock),
    `旧档位 ${val} 的隐藏 radio 丢失`);
}
const legacyOrder = [...typeBlock.matchAll(/data-value="([a-z_]+)"/g)].map((m) => m[1]);
ok(JSON.stringify(legacyOrder.slice(0, 4)) === JSON.stringify(LEGACY.map((x) => x[0])),
  '旧 4 个档位的顺序被改动');

const optVals = [...typeBlock.matchAll(/class="com-mode-dropdown-option[^"]*"[^>]*data-value="([a-z_]+)"/g)]
  .map((m) => m[1]);
const radioVals = [...typeBlock.matchAll(/name="comType" value="([a-z_]+)"/g)].map((m) => m[1]);
ok(JSON.stringify([...optVals].sort()) === JSON.stringify([...radioVals].sort()),
  `解说类型 option 与 radio 取值不一致：option=${optVals} radio=${radioVals}`);
ok(optVals.length === 4 && radioVals.length === 4,
  `解说类型必须回归 4 档（第三种形态已迁到剪辑模板），实际 option=${optVals.length} radio=${radioVals.length}`);
ok(!/series_deep/.test(typeBlock),
  '解说类型里仍残留 series_deep —— 会形成「双入口 + 半套形态」，必须移除');
ok(typeBlock.indexOf('com-mode-dropdown-sep') < 0,
  '解说类型里仍残留分组分隔线（第三模块迁走后此处应无分隔线）');

// ---------- C. 提交链路与映射 ----------
// 2026-11-24：映射从 tplEl.value === 'series' 扩成 includes(['series','douyin'])
//（抖音合规虽已从界面移除，映射里的旧值保留以兼容历史任务配置），锁新的真实写法。
ok(/commentary_type:\s*\(tplEl && \['series',\s*'douyin'\]\.includes\(tplEl\.value\)\)[\s\S]{0,60}?'series_deep'/.test(appJs),
  'comGetOptions() 缺少映射：剪辑模板为 series/douyin 时必须发 commentary_type=series_deep');
ok(/commentary_type:[\s\S]{0,220}?typeEl \? typeEl\.value : 'deep_hl'/.test(appJs),
  '非 series 分支必须仍从 :checked radio 读 commentary_type（透传链不能被改成常量）');
ok(/template: tplEl \? tplEl\.value : 'standard'/.test(appJs),
  "template 必须原样发模板值（series 要能被后端拼成 --template series）");
ok(/"--commentary-type",\s*commentary_type/.test(serverPy),
  '后端 _commentary_option_args 必须直接透传 --commentary-type（不设白名单）');
ok(/if template and template not in \("standard", "none", ""\):/.test(serverPy),
  '后端 --template 拼接分支被改动（series 非默认值，必须能透传下去）');

// ---------- D. 灰化与联动 ----------
ok(/const applyComTypeDisabled = \(\) => \{/.test(appJs),
  '缺少 applyComTypeDisabled（选剧集模板时「解说类型」应灰化而不是留着可点）');
ok(/comTypeDropdown\.classList\.toggle\('is-disabled',/.test(appJs),
  '解说类型灰化必须复用 .is-disabled 约定（styles.css:3297 已有样式）');
ok(/applyComSelectEnabled = \(\) => \{[\s\S]{0,500}?applyComTypeDisabled\(\)/.test(appJs),
  'applyComSelectEnabled 未调用 applyComTypeDisabled —— 切换模板时灰化不会跟着更新');
ok(/v === 'full_normal' \|\| v === 'full_deep' \|\| tv === 'series'/.test(appJs),
  'comHlSource 禁用规则未跟随 series 模板（会显示一个对知识卡隔断无效的开关）');
ok(/只有 deep_hl \/ normal_hl/.test(appJs) && /full_normal \/ full_deep 走完整转写稿/.test(appJs),
  '前两族联动的依据注释被改动（保留它说明旧行为为何如此）');

// ---------- E. 步骤明细落在审核面板按钮下方（2026-12-18）----------
// 三套桌面前端都要把同一个 #comStepsPanel 从进度条搬到 com-script-actions 下方；
// 只搬 DOM 不复制节点，面板收起/最小化还要能搬回底部，否则会复发「明细看不到」或重复节点。
const stepPlacementRepos = [
  ['video-downloader-app', repoRoot],
  ['video-downloader', join(repoRoot, '..', 'video-downloader')],
  ['video-downloader-win', join(repoRoot, '..', 'video-downloader-win')],
];
for (const [name, root] of stepPlacementRepos) {
  const h = readFileSync(join(root, 'web', 'index.html'), 'utf8');
  const j = readFileSync(join(root, 'web', 'app.js'), 'utf8');
  const c = readFileSync(join(root, 'web', 'styles.css'), 'utf8');
  const panelAt = h.indexOf('id="comScriptPanel"');
  ok(panelAt > 0, `${name}: index.html 找不到 comScriptPanel`);
  const panelBlock = h.slice(panelAt, panelAt + 9000);
  const actionsAt = panelBlock.indexOf('class="com-script-actions"');
  const hostAt = panelBlock.indexOf('id="comStepsReviewHost"');
  ok(actionsAt > 0 && hostAt > actionsAt,
    `${name}: 步骤明细宿主必须放在审核面板「保存修改 / 渲染」按钮下方`);
  ok(/const syncComStepsPlacement = \(\) => \{/.test(j)
      && /_stepsReviewHost\.appendChild\(sp\)/.test(j)
      && /_stepsBottomParent\.insertBefore\(sp, anchor\)/.test(j),
    `${name}: app.js 缺少步骤明细「搬进审核面板 / 搬回进度条」的同源搬运逻辑`);
  ok(/new MutationObserver\(\(\) => syncComStepsPlacement\(\)\)/.test(j),
    `${name}: 审核面板显示/隐藏/最小化时没有触发步骤明细重新归位`);
  ok(/\.com-steps-review-host/.test(c), `${name}: styles.css 缺少步骤明细宿主样式`);
}

console.log(`OK ${n} 项断言 · 第三种成片形态 + 解说类型回归 + 步骤明细归位（三端）`);
