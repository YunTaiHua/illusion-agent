"""
压缩提示词构建与格式化。
"""

from __future__ import annotations

import re

from illusion.services.compact.constants import (
    BASE_COMPACT_PROMPT,
    NO_TOOLS_PREAMBLE,
    NO_TOOLS_TRAILER,
)

UPDATE_COMPACT_PREAMBLE = """\
UPDATE MODE: The conversation already has a previous summary, provided inside
<previous-summary> tags below. Fold it together with the newer messages into ONE
updated summary. Keep unresolved tasks, user instructions, constraints and key file
paths from the previous summary; do not repeat it verbatim and do not drop items
that are still pending.

<previous-summary>
{previous_summary}
</previous-summary>

"""


def get_compact_prompt(
    custom_instructions: str | None = None,
    previous_summary: str | None = None,
) -> str:
    """构建发送给模型的完整压缩提示词。

    Args:
        custom_instructions: 用户附加的压缩指令
        previous_summary: 上一版摘要；提供时进入 update 模式，要求合并而非覆盖
    """
    prompt = NO_TOOLS_PREAMBLE + BASE_COMPACT_PROMPT
    if previous_summary and previous_summary.strip():
        prompt += "\n\n" + UPDATE_COMPACT_PREAMBLE.format(
            previous_summary=previous_summary.strip()
        )
    if custom_instructions and custom_instructions.strip():
        prompt += f"\n\nAdditional Instructions:\n{custom_instructions}"
    prompt += NO_TOOLS_TRAILER
    return prompt


def format_compact_summary(raw_summary: str) -> str:
    """移除 <analysis> 草稿并提取 <summary> 内容。"""
    text = re.sub(r"<analysis>[\s\S]*?</analysis>", "", raw_summary)
    m = re.search(r"<summary>([\s\S]*?)</summary>", text)
    if m:
        text = text.replace(m.group(0), f"Summary:\n{m.group(1).strip()}")
    text = re.sub(r"\n\n+", "\n\n", text)
    return text.strip()


def build_compact_summary_message(
    summary: str,
    *,
    suppress_follow_up: bool = False,
    recent_preserved: bool = False,
) -> str:
    """创建替换压缩历史的消息。"""
    from illusion.config.i18n import t

    formatted = format_compact_summary(summary)
    text = f"{t('compact_summary_prefix')}\n\n{formatted}"
    if recent_preserved:
        text += f"\n\n{t('compact_recent_preserved')}"
    if suppress_follow_up:
        text += t("compact_suppress_followup")
    return text
