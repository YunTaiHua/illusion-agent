/**
 * browserPreviewTabs 纯函数回归：激活守卫矩阵（node + typescript 转译，无测试框架依赖）
 */
const assert = require('assert');
const fs = require('fs');
const path = require('path');

const root = path.resolve(__dirname, '..', '..');
const ts = require(path.join(root, 'frontend/web/node_modules/typescript'));
const srcPath = path.join(root, 'frontend/web/src/lib/browserPreviewTabs.ts');
const source = fs.readFileSync(srcPath, 'utf8');
const js = ts.transpileModule(source, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 },
}).outputText;
const moduleBox = { exports: {} };
new Function('exports', 'require', 'module', js)(moduleBox.exports, require, moduleBox);
const {
  reconcileBrowserPreviewTabs,
  browserTabKey,
  BROWSER_PLACEHOLDER_KEY,
} = moduleBox.exports;

const fileTab = (key) => ({ key, path: key, kind: 'content', payload: null, loading: false });
const browserTab = (id) => ({
  key: browserTabKey(id),
  path: `https://${id}.example`,
  kind: 'browser',
  payload: null,
  loading: false,
  synthetic: true,
  browserTabId: id,
});
const placeholderTab = () => ({
  key: BROWSER_PLACEHOLDER_KEY,
  path: 'browser',
  kind: 'browser',
  payload: null,
  loading: false,
  synthetic: true,
});
const stateOf = (ids, open = true) => ({
  open,
  mode: 'desktop',
  tabs: ids.map((id) => ({ id, url: `https://${id}.example`, title: id, active: false })),
});
const closing = () => new Set();

// 1. 用户未切走：新 tab 落地 → 激活并消费标记
{
  const r = reconcileBrowserPreviewTabs({
    tabs: [fileTab('content|a.md'), browserTab('t1')],
    state: stateOf(['t1', 't2']),
    closingIds: closing(),
    activateNewest: true,
    activeKey: 'content|a.md',
    knownBrowserTabIds: new Set(['t1']),
    activateNewestBaseKey: 'content|a.md',
    placeholderHeld: true,
  });
  assert.strictEqual(r.activateNewest, false);
  assert.strictEqual(r.activateKey, browserTabKey('t2'));
}

// 2. 用户中途切走：新 tab 仅后台挂载，不抢焦点
{
  const r = reconcileBrowserPreviewTabs({
    tabs: [fileTab('content|a.md'), fileTab('content|b.md'), browserTab('t1')],
    state: stateOf(['t1', 't2']),
    closingIds: closing(),
    activateNewest: true,
    activeKey: 'content|b.md',
    knownBrowserTabIds: new Set(['t1']),
    activateNewestBaseKey: 'content|a.md',
    placeholderHeld: true,
  });
  assert.strictEqual(r.activateNewest, false);
  assert.strictEqual(r.activateKey, undefined);
  assert.ok(r.tabs.some((tb) => tb.key === browserTabKey('t2')));
}

// 3. 旧宿主 tab 基线（hook 已把首个 open 状态记入 known）：不算新 tab，不消费标记
{
  const r = reconcileBrowserPreviewTabs({
    tabs: [fileTab('content|a.md'), browserTab('t1')],
    state: stateOf(['t1']),
    closingIds: closing(),
    activateNewest: true,
    activeKey: 'content|a.md',
    knownBrowserTabIds: new Set(['t1']),
    activateNewestBaseKey: 'content|a.md',
    placeholderHeld: true,
  });
  assert.strictEqual(r.activateNewest, true);
  assert.strictEqual(r.activateKey, undefined);
}

// 4. 占位页兜底不得把已切到文件 tab 的用户拉回占位页
{
  const r = reconcileBrowserPreviewTabs({
    tabs: [fileTab('content|a.md'), placeholderTab()],
    state: stateOf([]),
    closingIds: closing(),
    activateNewest: true,
    activeKey: 'content|a.md',
    knownBrowserTabIds: new Set(),
    activateNewestBaseKey: 'content|a.md',
    placeholderHeld: true,
  });
  assert.strictEqual(r.activateKey, undefined);
  assert.strictEqual(r.activateNewest, true);
  assert.ok(r.tabs.some((tb) => tb.key === BROWSER_PLACEHOLDER_KEY));
}

// 5. 本就停在占位页：零 tab 状态维持占位页激活
{
  const r = reconcileBrowserPreviewTabs({
    tabs: [placeholderTab()],
    state: stateOf([]),
    closingIds: closing(),
    activateNewest: true,
    activeKey: BROWSER_PLACEHOLDER_KEY,
    knownBrowserTabIds: new Set(),
    activateNewestBaseKey: BROWSER_PLACEHOLDER_KEY,
    placeholderHeld: true,
  });
  assert.strictEqual(r.activateKey, BROWSER_PLACEHOLDER_KEY);
  assert.strictEqual(r.activateNewest, true);
}

// 6. 无激活项（activeKey=null）+ 新 tab 落地 → 激活最新
{
  const r = reconcileBrowserPreviewTabs({
    tabs: [browserTab('t1')],
    state: stateOf(['t1', 't2']),
    closingIds: closing(),
    activateNewest: true,
    activeKey: null,
    knownBrowserTabIds: new Set(['t1']),
    activateNewestBaseKey: null,
    placeholderHeld: true,
  });
  assert.strictEqual(r.activateNewest, false);
  assert.strictEqual(r.activateKey, browserTabKey('t2'));
}

// 7. 正在查看的浏览器 tab 被关闭 → 顺延邻居
{
  const r = reconcileBrowserPreviewTabs({
    tabs: [fileTab('content|a.md'), browserTab('t1'), browserTab('t2')],
    state: stateOf(['t2']),
    closingIds: closing(),
    activateNewest: false,
    activeKey: browserTabKey('t1'),
    placeholderHeld: true,
  });
  assert.strictEqual(r.activateKey, browserTabKey('t2'));
  assert.ok(!r.tabs.some((tb) => tb.key === browserTabKey('t1')));
}

console.log('PASS: browserPreviewTabs activation matrix');
