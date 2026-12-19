"""browserPreviewTabs 纯函数回归（Node + TypeScript 转译，运行前端源码）。

前端交互矩阵（activateNewest 基准键、占位页守卫、旧 tab 基线、tab 关闭顺延）
以轻量脚本锁住，不引入浏览器/DOM 测试框架。
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def test_browser_preview_tabs_activation_matrix() -> None:
    root = Path(__file__).parents[2]
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node.js is not installed')
    if not (root / 'frontend/web/node_modules/typescript/lib/typescript.js').exists():
        pytest.skip('frontend TypeScript dependency is not installed')
    script = Path(__file__).with_name('browser_preview_tabs_regression.cjs')
    result = subprocess.run(
        [node, str(script)],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'PASS: browserPreviewTabs activation matrix' in result.stdout
