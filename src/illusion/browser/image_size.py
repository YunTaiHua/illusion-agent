"""
图片尺寸解析。

桌面端桥接拿到的截图只有字节流（宽高由渲染进程产生，未随帧回传），
这里直接从 JPEG 头解析尺寸，供图片 token 估算与媒体预算使用。
"""

from __future__ import annotations

# SOF0/1/2/3/5/6/7/9/10/11/13/14/15：携带图像宽高的帧头标记
_SOF_MARKERS = frozenset({
    0xC0, 0xC1, 0xC2, 0xC3,
    0xC5, 0xC6, 0xC7,
    0xC9, 0xCA, 0xCB,
    0xCD, 0xCE, 0xCF,
})


def jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """从 JPEG 字节流解析 (width, height)；解析失败返回 (0, 0)。"""
    if len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return 0, 0

    index = 2
    length = len(data)
    while index + 3 < length:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker == 0xFF:
            index += 1
            continue
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        if index + 4 > length:
            break
        segment_length = int.from_bytes(data[index + 2:index + 4], "big")
        if marker in _SOF_MARKERS:
            if index + 9 > length:
                return 0, 0
            height = int.from_bytes(data[index + 5:index + 7], "big")
            width = int.from_bytes(data[index + 7:index + 9], "big")
            if width > 0 and height > 0:
                return width, height
            return 0, 0
        if segment_length < 2:
            break
        index += 2 + segment_length
    return 0, 0
