"""用户图片提交、历史重放与轮次判定回归测试。"""

from __future__ import annotations

import base64

from illusion.engine.messages import ConversationMessage, ImageAttachment, MediaBlock
from illusion.ui.runtime import user_replay_item

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(16)
PNG = base64.b64encode(PNG_BYTES).decode("ascii")


def _image(name: str = "shot.png") -> ImageAttachment:
    return ImageAttachment(id="img-1", filename=name, mime="image/png", data=PNG)


def test_image_attachment_validates_signature():
    image = _image()
    assert image.size > 0
    assert image.to_media_block().media_type == "image/png"


def test_image_only_user_message_counts_as_turn():
    message = ConversationMessage(role="user", content=[_image().to_media_block()])
    assert message.is_user_submission is True
    assert message.text == ""
    assert [item.filename for item in message.images] == ["shot.png"]


def test_user_replay_item_carries_structured_images():
    message = ConversationMessage.from_user_text("look")
    message.content.append(_image().to_media_block())
    item = user_replay_item(message)
    assert item["role"] == "user"
    assert item["text"] == "look"
    assert item["images"][0]["id"] == "img-1"
    assert isinstance(message.content[-1], MediaBlock)
