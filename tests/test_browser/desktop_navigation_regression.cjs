/**
 * 桌面浏览器导航回归夹具
 * ======================
 *
 * 供 test_desktop_navigation.py 启动真实 Electron 进程使用。直接转译并加载
 * browserHost.ts，保留生产导航超时，通过本地 HTTP 服务控制页面提交、
 * 重定向与阻塞脚本的释放时机。
 *
 * 验证超时前后标签页元数据与实际 URL 一致，并检查加载期工具、晚到加载和
 * 提交前失败。结束时关闭测试窗口、控制服务器与挂起响应，不访问外部网站。
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const http = require('node:http');
const {app, BrowserWindow} = require('electron');
const root = path.resolve(__dirname, '../..');
const ts = require(path.join(root, 'desktop/node_modules/typescript'));
const source = path.join(root, 'desktop/src/browserHost.ts');
const hostModule = new Module(source, module);
hostModule.filename = source;
hostModule.paths = Module._nodeModulePaths(path.dirname(source));
hostModule._compile(ts.transpileModule(fs.readFileSync(source, 'utf8'), {
  compilerOptions: {module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
}).outputText, source);
const {startBrowserHost} = hostModule.exports;
let host;
const windows = new Map();
const scripts = new Set();
let server;
const deadline = setTimeout(() => { console.error('Navigation regression deadline exceeded'); app.exit(1); }, 75000);

function post(op, payload={}) {
  return new Promise((resolve, reject) => {
    const request = http.request(host.getUrl() + '/command', {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-Illusion-Browser-Token': host.getToken()},
    }, response => {
      let text = '';
      response.on('data', chunk => { text += chunk; });
      response.on('end', () => { try { resolve(JSON.parse(text)); } catch (error) { reject(error); } });
    });
    request.on('error', reject);
    request.end(JSON.stringify({op, ...payload}));
  });
}
async function command(op, payload) {
  const response = await post(op, payload);
  assert.equal(response.ok, true, JSON.stringify(response));
  return response.result;
}
async function run() {
  await app.whenReady();
  server = http.createServer((request, response) => {
    if (request.url === '/blocked.js') { scripts.add(response); return; }
    if (request.url === '/redirect') {
      response.writeHead(302, {Location: '/committed'}); response.end(); return;
    }
    const held = request.url === '/committed';
    response.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'});
    response.end('<!doctype html><title>' + (held ? 'Committed' : 'Initial') + '</title>' +
      '<style>body{background:white}</style><h1>' + (held ? 'Committed navigation' : 'Initial page') + '</h1>' +
      (held ? '<script src="/blocked.js"></script>' : ''));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = 'http://127.0.0.1:' + server.address().port;
  host = startBrowserHost({getWindow: () => ({webContents: {send(_event, cmd) {
    if (cmd.kind === 'create' && !windows.has(cmd.tabId)) {
      const win = new BrowserWindow({show: false, width: 1280, height: 720,
        webPreferences: {backgroundThrottling: false}});
      windows.set(cmd.tabId, win);
      host.registerGuest(cmd.tabId, win.webContents.id);
      win.loadURL(cmd.url || 'about:blank').catch(() => {});
    }
  }}})});
  await host.ready;
  const initial = await command('newTab', {url: base + '/initial', waitLoad: true});
  const tabId = initial.tab.id;
  const wc = windows.get(tabId).webContents;
  const timeout = await post('navigate', {tabId, url: base + '/redirect'});
  assert.equal(timeout.ok, false);
  assert.match(timeout.error, /timed out.*domcontentloaded/);
  const actual = base + '/committed';
  assert.equal(wc.getURL(), actual);
  const tabs = await command('listTabs');
  assert.equal(tabs.tabs.find(tab => tab.id === tabId).url, actual, 'timeout must retain committed URL');
  assert.equal((await command('getActiveTab')).tab.url, actual);
  assert.equal(host.getTabs().find(tab => tab.id === tabId).url, actual);
  assert.equal((await command('evaluate', {tabId, expression: 'document.readyState'})).text, 'loading');
  assert.match((await command('snapshot', {tabId})).yaml, /Committed navigation/);
  assert((await command('screenshot', {tabId})).jpegBase64.length > 0);
  const loaded = new Promise(resolve => wc.once('did-finish-load', resolve));
  for (const response of scripts) response.end('window.loaded=true;');
  scripts.clear();
  await loaded;
  assert.equal((await command('getActiveTab')).tab.url, actual, 'late load must retain committed URL');
  // A URL rejected before commit must not overwrite the existing live page.
  const invalid = await post('navigate', {tabId, url: 'http://['});
  assert.equal(invalid.ok, false);
  assert.equal((await command('getActiveTab')).tab.url, wc.getURL());
  assert.equal(wc.getURL(), actual);
  console.log('PASS: reused-tab redirect timeout preserves actual URL, loading-time tools, late load, pre-commit failure.');
}
app.on('window-all-closed', () => {});
run().then(() => cleanup(0)).catch(error => { console.error(error); cleanup(1); });
function cleanup(code) {
  clearTimeout(deadline);
  for (const response of scripts) response.end();
  host?.close();
  for (const win of windows.values()) if (!win.isDestroyed()) win.destroy();
  server?.close();
  app.exit(code);
}
