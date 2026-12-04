"""快照脚本双端同源漂移测试（桌面 browserHost.ts 常量 vs Python snapshot.py）"""
from pathlib import Path
import re

from illusion.browser.playwright_backend import SCROLL_OBSERVER_SCRIPT
from illusion.browser.snapshot import SNAPSHOT_SCRIPT


def test_snapshot_script_in_sync_with_desktop() -> None:
    ts = (Path(__file__).parents[2] / "desktop" / "src" / "browserHost.ts").read_text(encoding="utf-8")
    m = re.search(r"const SNAPSHOT_SCRIPT = (?:String\.raw)?`([\s\S]*?)`;", ts)
    assert m, "browserHost.ts 中未找到 SNAPSHOT_SCRIPT 常量"
    assert m.group(1).strip() == SNAPSHOT_SCRIPT.strip(), (
        "桌面端快照脚本与 Python 端漂移——两套运行时各自内联一份，"
        "漂移会让 ref 体系/快照行为不一致（历史 P0）。请同步两份脚本。"
    )


def test_scroll_observer_script_in_sync_with_desktop() -> None:
    ts = (Path(__file__).parents[2] / "desktop" / "src" / "browserHost.ts").read_text(encoding="utf-8")
    match = re.search(r"const SCROLL_OBSERVER_SCRIPT = String\.raw`([\s\S]*?)`;", ts)
    assert match, "browserHost.ts 中未找到 SCROLL_OBSERVER_SCRIPT"
    assert match.group(1).strip() == SCROLL_OBSERVER_SCRIPT.strip()


def test_scroll_observer_tracks_nested_containers_and_respects_boundaries() -> None:
    import json
    import shutil
    import subprocess

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")
    script = "const observe = (" + SCROLL_OBSERVER_SCRIPT + ");\n" + r'''
const assert = require('node:assert/strict');
const doc = {defaultView: {getComputedStyle: el => el.style}};
function el(parent, {width=100, height=100, sw=100, sh=100, overflow='visible', overscroll='auto'}={}) {
  return {parentElement: parent, ownerDocument: doc, isConnected: true,
    scrollLeft: 0, scrollTop: 0, clientWidth: width, clientHeight: height, scrollWidth: sw, scrollHeight: sh,
    style: {overflowX: overflow, overflowY: overflow, overscrollBehaviorX: overscroll, overscrollBehaviorY: overscroll},
    getRootNode: () => doc,
    scrollBy(d) { this.scrollLeft=Math.max(0,Math.min(this.scrollWidth-this.clientWidth,this.scrollLeft+d.left));
      this.scrollTop=Math.max(0,Math.min(this.scrollHeight-this.clientHeight,this.scrollTop+d.top)); },
  };
}
const root=el(null,{sw:1000,sh:1000});doc.scrollingElement=root;
const inner=el(root,{sw:1000,sh:1000,overflow:'auto'});
const leaf=el(inner);doc.elementFromPoint=()=>leaf;global.document=doc;
(async () => {
  let probe=observe({x:10,y:10,dx:0,dy:100});inner.scrollTop=100;
  let res=await probe.read();assert.equal(res.moved,true);assert.equal(res.y,100);assert.equal(root.scrollTop,0);
  probe=observe({x:10,y:10,dx:100,dy:0});res=await probe.fallback();assert.equal(res.x,100);assert.equal(root.scrollLeft,0);
  inner.scrollTop=900;inner.style.overscrollBehaviorY='contain';
  probe=observe({x:10,y:10,dx:0,dy:100});res=await probe.fallback();assert.equal(res.moved,false);assert.equal(root.scrollTop,0);
  inner.style.overscrollBehaviorY='auto';probe=observe({x:10,y:10,dx:0,dy:100});
  res=await probe.fallback();assert.equal(res.moved,true);assert.equal(root.scrollTop,100);
  inner.scrollTop=100;probe=observe({x:10,y:10,dx:0,dy:-50});res=await probe.fallback();assert.equal(res.y,50);
  inner.scrollLeft=0;inner.scrollTop=0;root.scrollLeft=0;root.scrollTop=0;
  probe=observe({x:10,y:10,dx:0,dy:-50});res=await probe.fallback();assert.equal(res.moved,false);
  // 滚轮换算偏大（Electron 实测 100px 请求移动 158px）：补差回请求量
  inner.scrollTop=0;probe=observe({x:10,y:10,dx:0,dy:100});inner.scrollTop=158;
  res=await probe.read();assert.equal(res.y,100);assert.equal(inner.scrollTop,100);
  // 滚轮换算偏小：补足到请求量
  inner.scrollTop=0;probe=observe({x:10,y:10,dx:0,dy:100});inner.scrollTop=40;
  res=await probe.read();assert.equal(res.y,100);assert.equal(inner.scrollTop,100);
  console.log(JSON.stringify({passed:true}));
})().catch((error) => { console.error(error); process.exit(1); });
'''
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=10, check=True)
    assert json.loads(result.stdout) == {"passed": True}
