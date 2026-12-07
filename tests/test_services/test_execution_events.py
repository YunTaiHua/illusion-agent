"""执行过程侧车的读写、容错与会话绑定测试。"""

from __future__ import annotations

import shutil

from illusion.services.execution_events import _event_path, read_events, record_event


def test_record_and_read_events(tmp_path):
    record_event(tmp_path, "t1", {"type": "start", "tool_name": "agent"})
    record_event(tmp_path, "t1", {"type": "progress", "message": "ok"})
    record_event(tmp_path, "t1", {"type": "result", "output": "done"})

    assert [e["type"] for e in read_events(tmp_path, "t1")] == ["start", "progress", "result"]
    assert read_events(tmp_path, "missing") == []


def test_corrupt_line_does_not_break_following_events(tmp_path):
    record_event(tmp_path, "t", {"type": "start"})
    with _event_path(tmp_path, "t").open("a", encoding="utf-8") as handle:
        handle.write('{"type": "progress"')
    record_event(tmp_path, "t", {"type": "result", "output": "ok"})

    assert [e["type"] for e in read_events(tmp_path, "t")] == ["start", "result"]


def test_events_are_removed_with_session_directory(tmp_path):
    """过程保存在会话目录内，删除会话目录即清理。"""
    session_dir = tmp_path / "session-1"
    session_dir.mkdir()
    record_event(session_dir, "t", {"type": "result", "output": "ok"})
    assert _event_path(session_dir, "t").is_file()

    shutil.rmtree(session_dir)
    assert read_events(session_dir, "t") == []


def test_tool_identifier_cannot_escape_session_directory(tmp_path):
    record_event(tmp_path, "../../passwd", {"type": "result", "output": "x"})
    path = _event_path(tmp_path, "../../passwd")
    assert tmp_path in path.parents
    assert ".." not in str(path.relative_to(tmp_path))
