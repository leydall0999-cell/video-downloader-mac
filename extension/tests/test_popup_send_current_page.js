// 「发送当前页」投递链路守卫（2026-12-23 用户实测「发送当前页 app 没收到」）。
//
// 从 popup.js 抽真实实现跑假 chrome API，钉死三件事：
//   ① 目标标签页优先取 state.tabId（与嗅探列表同源），tabs.get 失败才退回 tabs.query；
//   ② 失败必须写进 #sendNote（旧代码 failSend 只写 .item-msg，工具栏按钮没有该节点 → 静默）；
//   ③ 金牌影院族页面复用同页嗅探条目的播放页地址与媒体原名，与「下载」按钮口径一致。
'use strict';

const fs = require('fs');
const path = require('path');
const vm = require('vm');

let PASS = 0;
let FAIL = 0;
function check(name, cond, extra) {
  if (cond) { PASS++; console.log('  ✅ ' + name); }
  else { FAIL++; console.log('  ❌ ' + name + (extra !== undefined ? '  → ' + extra : '')); }
}

const js = fs.readFileSync(path.join(__dirname, '..', 'popup.js'), 'utf8');

function extractFn(name) {
  const start = js.indexOf('function ' + name + '(');
  if (start < 0) throw new Error('找不到函数 ' + name);
  let depth = 0, started = false;
  for (let i = start; i < js.length; i++) {
    if (js[i] === '{') { depth++; started = true; }
    else if (js[i] === '}') { depth--; if (started && depth === 0) return js.slice(start, i + 1); }
  }
  throw new Error('函数括号不闭合 ' + name);
}

const consts = js.match(/var LOCAL_RESIGN_[^;]+;/g) || [];
const src = consts.join('\n') + '\n' +
  ['sameTabUrl', 'isLocalResignPage', 'downloadTargetOf', 'qualityForItem',
   'postSend', 'sendCurrentPage'].map(extractFn).join('\n');

const PLAY = 'https://nmwchxx.com/vod/play/121064/sid/1009669';
const CDN = 'https://ppvod011.blbtgg.com/splitOut/20240805/453441/V/index.m3u8?auth_key=1797992984-x&whip=223.104.79.59';

function makeCtx(opts) {
  const notes = [];
  const sent = [];
  let lastPayload = null;
  const ctx = {
    state: Object.assign({ endpoint: 'http://127.0.0.1:8321', quality: '1080',
      carryCookie: true, tabId: 42, videoDuration: 0, items: [] }, opts.state || {}),
    URL: URL,
    noteText: (t) => notes.push(t),
    sent: sent,
    chrome: {
      runtime: { lastError: opts.runtimeError || null },
      tabs: {
        get: function (tid, cb) {
          if (opts.getFails) { ctx.chrome.runtime.lastError = { message: 'no such tab' }; cb(null); return; }
          cb(opts.tab || { id: tid, url: PLAY, title: '传奇皇帝朱元璋 第18集' });
        },
        query: function (q, cb) {
          ctx.chrome.runtime.lastError = opts.runtimeError || null;
          cb([opts.queryTab || { id: 99, url: PLAY, title: '查询回退标题' }]);
        }
      }
    },
    sendItemWithNote: function (it) {
      sent.push(it);
      ctx.postSend('http://127.0.0.1:8321', it, true);
    },
    fetch: function (url, opt) {
      lastPayload = JSON.parse(opt.body);
      return Promise.resolve({ ok: true, status: 200, json: function () { return { send_id: 'sid1' }; } });
    }
  };
  // 把 note 注入为全局函数（源码里 function note(_btn, text, isErr) 调用 el.textContent）
  ctx.note = function (_btn, text) { notes.push(text); };
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  return { ctx: ctx, notes: notes, sent: sent, payload: () => lastPayload };
}

console.log('▶ 扩展「发送当前页」投递链路');

// ① 金牌影院：同页嗅探条目存在 → 用播放页 + 媒体原名，不发 CDN 直链
{
  const h = makeCtx({
    state: { items: [{ url: CDN, kind: 'playlist', pageUrl: PLAY,
      pageTitle: '传奇皇帝朱元璋 第18集', title: '传奇皇帝朱元璋_国产剧_第18集', cookie: 'k=v' }] }
  });
  h.ctx.sendCurrentPage({ disabled: false, textContent: '发送当前页' });
  check('金牌影院：优先用 state.tabId 对应标签页', h.sent.length === 1 && h.sent[0].url === PLAY,
    h.sent[0] && h.sent[0].url);
  check('金牌影院：沿用嗅探条目的媒体原名', h.sent[0].title === '传奇皇帝朱元璋_国产剧_第18集', h.sent[0].title);
  check('金牌影院：kind=page', h.sent[0].kind === 'page');
  check('金牌影院：实际 payload.referer/page_url 指向播放页',
    h.payload().referer === PLAY && h.payload().page_url === PLAY,
    JSON.stringify(h.payload()));
  check('金牌影院：绝不把 CDN 直链送出去', h.sent[0].url !== CDN);
}

// ② 非重签站点：直接发当前页地址
{
  const h = makeCtx({ tab: { id: 42, url: 'https://www.youtube.com/watch?v=abc', title: 'YT 视频' } });
  h.ctx.sendCurrentPage({ disabled: false, textContent: '发送当前页' });
  check('普通站点：发送当前页地址', h.sent[0].url === 'https://www.youtube.com/watch?v=abc');
  check('普通站点：标题取标签页标题', h.sent[0].title === 'YT 视频');
}

// ③ tabs.get 失败 → 退回 tabs.query
{
  const h = makeCtx({ getFails: true, queryTab: { id: 99, url: 'https://example.com/w', title: '回退页' } });
  h.ctx.sendCurrentPage({ disabled: false, textContent: '发送当前页' });
  check('tabs.get 失败时退回 tabs.query', h.sent.length === 1 && h.sent[0].url === 'https://example.com/w');
}

// ④ 非网页地址：必须有可见提示（旧代码静默 return / failSend 写不存在的 .item-msg）
{
  const h = makeCtx({ tab: { id: 42, url: 'chrome://extensions', title: '扩展' },
    queryTab: { id: 42, url: 'chrome://extensions', title: '扩展' } });
  const btn = { disabled: false, textContent: '发送当前页' };
  h.ctx.sendCurrentPage(btn);
  check('非网页地址：给出可见错误提示', h.notes.some((t) => t.indexOf('不是网页地址') >= 0), h.notes);
  check('非网页地址：不投递', h.sent.length === 0);
  check('非网页地址：按钮可重试', btn.disabled === false && btn.textContent === '发送当前页');
}

// ⑤ runtime.lastError：必须有可见提示
{
  const h = makeCtx({ getFails: true, runtimeError: { message: 'permission denied' } });
  const btn = { disabled: false, textContent: '发送当前页' };
  h.ctx.sendCurrentPage(btn);
  check('tabs.query 失败：给出可见错误提示', h.notes.some((t) => t.indexOf('读取当前标签页失败') >= 0), h.notes);
}

console.log('\n结果：' + PASS + ' passed, ' + FAIL + ' failed');
process.exit(FAIL ? 1 : 0);
