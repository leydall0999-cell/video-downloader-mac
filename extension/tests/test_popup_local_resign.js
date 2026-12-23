// 金牌影院（nmwchxx.com 族）扩展「下载」按钮改发播放页地址（2026-12-23）。
//
// 背景：CDN m3u8 带 whip=<请求方IP>，浏览器嗅探到的直链交给桌面端直下 44/44 全 403；
// 播放页地址交给桌面端本机自签 API 重签则 7/8 成功。本测试从 popup.js 抽取真实
// 实现函数，用假 fetch 断言实际投递的 payload，防止后续改回发 CDN 直链。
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

// 从真实源码中精确截取要测的函数（不复制实现，避免测试与实现脱节）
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
  ['qualityForItem', 'downloadTargetOf', 'isLocalResignPage', 'postSend'].map(extractFn).join('\n');

let lastPayload = null;
const ctx = {
  state: { quality: '1080', videoDuration: 0 },
  URL: URL,
  fetch: function (url, opt) {
    lastPayload = JSON.parse(opt.body);
    return Promise.resolve({ ok: true, status: 200, json: function () { return { send_id: 'sid1' }; } });
  }
};
vm.createContext(ctx);
vm.runInContext(src, ctx);

const PLAY = 'https://nmwchxx.com/vod/play/121064/sid/997592';
const CDN = 'https://ppvod011.blbtgg.com/splitOut/20240803/447953/V/index.m3u8?auth_key=1797938370-x&whip=223.104.79.59';

console.log('▶ 扩展下载按钮：本机重签站点改发播放页地址');

check('识别金牌影院播放页', ctx.isLocalResignPage(PLAY));
check('识别老域名 chrqj.com 播放页', ctx.isLocalResignPage('https://chrqj.com/vod/play/121064/997592'));
check('识别同族换域 nmwabc.com 播放页', ctx.isLocalResignPage('https://nmwabc.com/vod/play/121064/997592'));
check('不把首页当播放页', !ctx.isLocalResignPage('https://nmwchxx.com/'));
check('不把其他站点播放页误判', !ctx.isLocalResignPage('https://example.com/vod/play/1/2'));
check('不把 CDN 直链当播放页', !ctx.isLocalResignPage(CDN));

const nmwItem = {
  url: CDN, mime: 'application/vnd.apple.mpegurl', kind: 'playlist',
  referer: 'https://nmwchxx.com/', pageUrl: PLAY, pageTitle: '传奇皇帝朱元璋',
  title: '传奇皇帝朱元璋 第35集', cookie: 'k=v', size: 1234, duration: 2700
};
ctx.postSend('http://127.0.0.1:8321', nmwItem, true);
check('金牌影院：payload.url 改为播放页', lastPayload.url === PLAY, lastPayload.url);
check('金牌影院：kind=page（桌面端按解析类带 quality）', lastPayload.kind === 'page', lastPayload.kind);
check('金牌影院：quality 保留', lastPayload.quality === '1080', lastPayload.quality);
check('金牌影院：媒体原名保留（任务名不变成数字串）', lastPayload.title === '传奇皇帝朱元璋 第35集', lastPayload.title);
check('金牌影院：referer/page_url 指向播放页', lastPayload.referer === PLAY && lastPayload.page_url === PLAY);
check('金牌影院：cookie 仍透传', lastPayload.cookie === 'k=v');

const otherItem = {
  url: 'https://cdn.example.com/video.mp4', mime: 'video/mp4', kind: 'media',
  referer: 'https://other.com/', pageUrl: 'https://other.com/watch/123',
  title: '别的视频', cookie: '', size: 999, duration: 100
};
ctx.postSend('http://127.0.0.1:8321', otherItem, true);
check('其他站点：仍发媒体直链（行为不变）', lastPayload.url === otherItem.url, lastPayload.url);
check('其他站点：kind 不变', lastPayload.kind === 'media', lastPayload.kind);
check('其他站点：直链不带 quality', lastPayload.quality === '', lastPayload.quality);

console.log('\n结果：' + PASS + ' passed, ' + FAIL + ' failed');
process.exit(FAIL ? 1 : 0);
