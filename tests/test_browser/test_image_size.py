"""JPEG 尺寸解析测试。"""

from __future__ import annotations

from illusion.browser.image_size import jpeg_dimensions


def _jpeg_with_sof(width: int, height: int) -> bytes:
    """构造只含 SOF0 段的最小 JPEG 头（足够解析宽高）。"""
    sof = (
        b"\xff\xc0"
        + (17).to_bytes(2, "big")          # 段长度
        + bytes([8])                        # 精度
        + height.to_bytes(2, "big")
        + width.to_bytes(2, "big")
        + bytes([3]) + bytes(9)             # 分量数与分量表
    )
    return b"\xff\xd8" + sof


def test_jpeg_dimensions_parses_sof():
    assert jpeg_dimensions(_jpeg_with_sof(160, 120)) == (160, 120)


def test_jpeg_dimensions_skips_non_sof_segments():
    app0 = b"\xff\xe0" + (16).to_bytes(2, "big") + bytes(14)
    data = b"\xff\xd8" + app0 + _jpeg_with_sof(800, 600)[2:]
    assert jpeg_dimensions(data) == (800, 600)


def test_jpeg_dimensions_rejects_invalid_data():
    assert jpeg_dimensions(b"") == (0, 0)
    assert jpeg_dimensions(b"\x89PNG\r\n\x1a\n") == (0, 0)
