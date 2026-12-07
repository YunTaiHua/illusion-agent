"""执行过程事件的会话内持久化。

右侧执行详情需要在刷新、重开标签页后仍能看到已发生的思考、工具与输出。
本模块把过程按「会话目录 + 工具调用」追加为 JSONL 侧车文件，与模型上下文
完全独立；由于文件位于会话目录内，删除会话时会随目录一起清理。

设计约束：
    - 路径由会话目录派生，工具 ID 只参与哈希，客户端无法拼接路径；
    - 保存完整过程，不做时间清理或条数截断；
    - 读取时跳过损坏末行，不影响后续有效事件。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from typing import Any

_WRITE_LOCK = threading.Lock()


def _digest(value: str) -> str:
    """把工具调用 ID 转为定长十六进制串，避免进入文件路径。"""
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:24]


def _event_path(session_dir: str | Path, tool_use_id: str) -> Path:
    """定位单个工具调用的过程文件（位于会话目录内）。"""
    return Path(session_dir) / "execution-events" / f"{_digest(tool_use_id)}.jsonl"


def record_event(session_dir: str | Path, tool_use_id: str, event: dict[str, Any]) -> None:
    """追加一条过程事件；写盘失败不影响工具执行与主对话。"""
    if not session_dir or not tool_use_id:
        return
    try:
        line = (json.dumps({"ts": time.time(), **event}, ensure_ascii=False) + "\n").encode("utf-8")
    except (TypeError, ValueError):
        return
    path = _event_path(session_dir, tool_use_id)
    # 会话目录已删除时不再重建（迟到的后台结果不能复活已删会话目录）
    if not Path(session_dir).is_dir():
        return
    try:
        with _WRITE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            # 崩溃可能留下无换行的半行：先补齐换行再追加，保证后续
            # 事件仍可解析，而不是整行被前面的残片污染。
            with path.open("a+b") as handle:
                handle.seek(0, 2)
                if handle.tell() > 0:
                    handle.seek(-1, 2)
                    if handle.read(1) != b"\n":
                        handle.seek(0, 2)
                        handle.write(b"\n")
                handle.seek(0, 2)
                handle.write(line)
    except OSError:
        return


def record_events(session_dir: str | Path, tool_use_id: str, events: list[dict[str, Any]]) -> None:
    """批量追加过程事件，合并为一次打开/写入，降低流式热路径 I/O。"""
    if not session_dir or not tool_use_id or not events:
        return
    lines: list[str] = []
    for event in events:
        try:
            lines.append(json.dumps({"ts": time.time(), **event}, ensure_ascii=False))
        except (TypeError, ValueError):
            continue
    if not lines:
        return
    path = _event_path(session_dir, tool_use_id)
    # 会话目录已删除时不再重建（迟到的后台结果不能复活已删会话目录）
    if not Path(session_dir).is_dir():
        return
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    try:
        with _WRITE_LOCK:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a+b") as handle:
                handle.seek(0, 2)
                if handle.tell() > 0:
                    handle.seek(-1, 2)
                    if handle.read(1) != b"\n":
                        handle.seek(0, 2)
                        handle.write(b"\n")
                handle.seek(0, 2)
                handle.write(payload)
    except OSError:
        return


def read_events(session_dir: str | Path, tool_use_id: str) -> list[dict[str, Any]]:
    """读取指定工具调用的全部过程事件；文件缺失返回空列表。"""
    if not session_dir or not tool_use_id:
        return []
    path = _event_path(session_dir, tool_use_id)
    # 会话目录已删除时不再重建（迟到的后台结果不能复活已删会话目录）
    if not Path(session_dir).is_dir():
        return []
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            events.append(item)
    return events
