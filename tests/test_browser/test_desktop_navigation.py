"""
桌面浏览器导航测试模块
======================

启动真实 Electron 控制服务器，验证复用标签页经重定向并提交后，等待 DOM
就绪超时不会使标签页元数据回退到旧 URL。

覆盖范围：
    - 加载期间标签页列表、激活页与浏览器实际 URL 保持一致
    - 超时后快照、求值与截图仍可执行，晚到加载不破坏状态
    - 提交前被拒绝的无效 URL 不覆盖现有页面

运行条件：
    需要安装桌面 Electron 运行时；Linux 另需图形显示环境。条件不足时显式
    跳过，JavaScript 夹具直接加载源码且保留生产导航超时配置。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(sys.platform == 'linux' and not os.environ.get('DISPLAY'), reason='Electron requires a display')
def test_reused_tab_timeout_preserves_committed_url():
    """复用 tab 经重定向并提交后超时，列表、激活 tab 与真实 URL 仍相同。"""
    root = Path(__file__).parents[2]
    executable = root / 'desktop/node_modules/electron/dist' / (
        'electron.exe' if sys.platform == 'win32' else
        'Electron.app/Contents/MacOS/Electron' if sys.platform == 'darwin' else 'electron'
    )
    if not executable.exists():
        pytest.skip('Desktop Electron runtime is not installed')
    environment = dict(os.environ)
    environment.pop('ELECTRON_RUN_AS_NODE', None)
    script = Path(__file__).with_name('desktop_navigation_regression.cjs')
    result = subprocess.run([str(executable), str(script)], cwd=root, env=environment,
                            capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'PASS: reused-tab redirect timeout' in result.stdout
