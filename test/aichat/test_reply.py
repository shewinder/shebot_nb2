"""reply 管道单元测试（build_reply 解析逻辑）

覆盖：显式媒体发送、裸句柄隔离、保序、空白容错、缺失标识符降级、
消息内去重、会话级去重、session=None 降级和 @ 解析。

需要 nonebot.init()（reply.py 依赖 hoshino 的 Message 等）。

用法:
  cd /root/bot/shebot_nb2
  .venv/bin/python test/aichat/test_reply.py
"""
import base64
from io import BytesIO
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from PIL import Image

from dotenv import load_dotenv

_PROJECT_ROOT = Path(__file__).parent.parent.parent.resolve()
load_dotenv(str(_PROJECT_ROOT / ".env.prod"))

import nonebot  # noqa: E402
nonebot.init()

sys.path.insert(0, str(_PROJECT_ROOT))

from hoshino.modules.aichat.aichat.reply import _resolve_image_segment, build_reply  # noqa: E402
from hoshino.modules.aichat.aichat.session import Session  # noqa: E402
from hoshino.modules.aichat.aichat.tools.builtin import store_images  # noqa: E402


class FakeImageStore:
    def __init__(self, entries=None, list_entries=None):
        self.entries = entries or {}
        self.list_entries = list_entries or []

    def get(self, identifier):
        if identifier not in self.entries:
            return None
        return SimpleNamespace(identifier=identifier, file_path=Path("x.png"))

    def list_all(self):
        return self.list_entries

    def clear(self):
        pass


class TestBuildReply(unittest.IsolatedAsyncioTestCase):
    def _session_with(self, entries=None, list_entries=None):
        s = Session("reply_test_1", 1)
        s._image_store = FakeImageStore(entries, list_entries)
        return s

    async def test_order_preserved(self):
        s = self._session_with({"<ai_image_1>": {}})
        parts = await build_reply("前[[send_image:ai_image_1]]后", s)
        self.assertEqual([p.kind for p in parts], ["text", "image", "text"])
        self.assertEqual(parts[0].text, "前")
        self.assertEqual(parts[1].identifier, "<ai_image_1>")
        self.assertEqual(parts[2].text, "后")

    async def test_whitespace_tolerance(self):
        s = self._session_with({"<ai_image_1>": {}})
        parts = await build_reply("图[[ send_image : ai_image_1 ]]完", s)
        self.assertEqual([p.kind for p in parts], ["text", "image", "text"])

    async def test_bare_identifiers_do_not_send(self):
        s = self._session_with({"<ai_image_1>": {}})
        content = "<user_image_1> <ai_image_1> <user_video_1> <ai_video_1>"
        parts = await build_reply(content, s)
        self.assertTrue(all(p.kind == "text" for p in parts))
        self.assertEqual("".join(p.text for p in parts), content)

    async def test_missing_identifier_literal(self):
        s = self._session_with({})
        parts = await build_reply("看 [[send_image:ai_image_99]]", s)
        self.assertTrue(all(p.kind == "text" for p in parts))
        self.assertIn("<ai_image_99>", "".join(p.text for p in parts))

    async def test_duplicate_dedup(self):
        s = self._session_with({"<ai_image_1>": {}})
        parts = await build_reply(
            "a[[send_image:ai_image_1]]b[[send_image:ai_image_1]]c", s)
        images = [p for p in parts if p.kind == "image"]
        self.assertEqual(len(images), 1)
        self.assertEqual("".join(p.text for p in parts if p.kind == "text"), "abc")

    async def test_turn_dedup(self):
        s = self._session_with({"<ai_image_1>": {}})
        s._turn_sent_images.add("<ai_image_1>")
        parts = await build_reply("a[[send_image:ai_image_1]]", s)
        self.assertNotIn("image", [p.kind for p in parts])

    async def test_turn_dedup_does_not_repeat_text_between_identifiers(self):
        identifiers = {f"<ai_image_{index}>": {} for index in range(1, 5)}
        s = self._session_with(identifiers)
        s._turn_sent_images.update({"<ai_image_1>", "<ai_image_2>", "<ai_image_3>"})
        content = (
            "四页成品如下：\n\n"
            "[[send_image:ai_image_1]] [[send_image:ai_image_2]] "
            "[[send_image:ai_image_3]] [[send_image:ai_image_4]]\n\n处理完成"
        )

        parts = await build_reply(content, s)

        self.assertEqual([p.identifier for p in parts if p.kind == "image"], ["<ai_image_4>"])
        self.assertEqual(
            "".join(p.text for p in parts if p.kind == "text"),
            "四页成品如下：\n\n\n\n处理完成",
        )

    async def test_session_none_literal(self):
        parts = await build_reply("图[[send_image:ai_image_1]]", None)
        self.assertTrue(all(p.kind == "text" for p in parts))
        self.assertIn("<ai_image_1>", "".join(p.text for p in parts))

    async def test_at_token(self):
        s = self._session_with({})
        parts = await build_reply("<@12345>你好", s)
        self.assertEqual(parts[0].kind, "at")
        self.assertEqual(parts[0].qq_id, 12345)
        self.assertEqual(parts[1].text, "你好")

    async def test_short_digits_not_treated_as_at(self):
        """3 位数字不是合法 QQ 号，应保持字面文本"""
        s = self._session_with({})
        parts = await build_reply("<@123>你好", s)
        self.assertTrue(all(p.kind == "text" for p in parts))
        self.assertIn("<@123>", parts[0].text)

    async def test_unreferenced_new_image_is_not_attached(self):
        s = self._session_with(
            {"<ai_image_2>": {}},
            [SimpleNamespace(source="ai", identifier="<ai_image_2>", created_at=1.0)],
        )
        parts = await build_reply("无引用", s)
        self.assertEqual([p for p in parts if p.kind == "image"], [])


    async def test_user_video_identifier(self):
        """用户视频标识符 <user_video_1> 解析为 video part"""
        s = Session("reply_video_1", 1)
        fake_video_store = SimpleNamespace(get=lambda norm: SimpleNamespace(file_path=Path("v.mp4")) if norm == "<user_video_1>" else None)
        s._video_store = fake_video_store
        parts = await build_reply("看这段[[send_video:user_video_1]]视频", s)
        kinds = [p.kind for p in parts]
        self.assertEqual(kinds, ["text", "video", "text"])
        self.assertEqual(parts[1].identifier, "<user_video_1>")

    async def test_missing_video_identifier_literal(self):
        s = Session("reply_video_2", 1)
        s._video_store = SimpleNamespace(get=lambda norm: None)
        parts = await build_reply("看[[send_video:ai_video_9]]", s)
        self.assertTrue(all(p.kind == "text" for p in parts))
        self.assertIn("<ai_video_9>", "".join(p.text for p in parts))

    async def test_explicit_send_marker_is_not_stage_limited(self):
        s = self._session_with({"<ai_image_1>": {}})
        parts = await build_reply("已生成[[send_image:ai_image_1]]", s)
        self.assertEqual([p.kind for p in parts], ["text", "image"])

    async def test_type_mismatch_is_not_sent(self):
        s = Session("reply_mismatch", 1)
        s._video_store = SimpleNamespace(get=lambda norm: SimpleNamespace() if norm == "<ai_video_1>" else None)
        parts = await build_reply("[[send_image:ai_video_1]]", s)
        self.assertTrue(all(p.kind == "text" for p in parts))
        self.assertEqual("".join(p.text for p in parts), "<ai_video_1>")


def _make_animated_gif_bytes() -> bytes:
    frame1 = Image.new("RGB", (4, 4), (255, 0, 0))
    frame2 = Image.new("RGB", (4, 4), (0, 0, 255))
    buf = BytesIO()
    frame1.save(buf, format="GIF", save_all=True, append_images=[frame2], duration=100, loop=0)
    return buf.getvalue()


class TestGifImageSending(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_image_segment_preserves_animated_gif(self):
        gif_bytes = _make_animated_gif_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            gif_path = Path(tmp) / "ai_image_1.gif"
            gif_path.write_bytes(gif_bytes)
            s = Session("reply_gif_1", 1)
            s._image_store = SimpleNamespace(
                get=lambda ident: SimpleNamespace(identifier=ident, file_path=gif_path)
                if ident == "<ai_image_1>"
                else None
            )

            seg = _resolve_image_segment(s, "<ai_image_1>")
            self.assertIsNotNone(seg)
            self.assertEqual(seg.type, "image")
            file_val = seg.data["file"]
            self.assertTrue(file_val.startswith("base64://"))
            decoded = base64.b64decode(file_val[len("base64://"):])
            self.assertEqual(decoded, gif_bytes)
            with Image.open(BytesIO(decoded)) as img:
                self.assertEqual(img.format, "GIF")
                self.assertTrue(getattr(img, "is_animated", False))
                self.assertEqual(getattr(img, "n_frames", 1), 2)

    async def test_resolve_image_segment_empty_file_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            empty_path = Path(tmp) / "ai_image_1.gif"
            empty_path.write_bytes(b"")
            s = Session("reply_gif_empty", 1)
            s._image_store = SimpleNamespace(
                get=lambda ident: SimpleNamespace(identifier=ident, file_path=empty_path)
            )
            self.assertIsNone(_resolve_image_segment(s, "<ai_image_1>"))

    async def test_store_images_download_preserves_gif_without_reencoding(self):
        gif_bytes = _make_animated_gif_bytes()
        transport = httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                content=gif_bytes,
                headers={"Content-Type": "application/octet-stream"},
            )
        )
        real_async_client = httpx.AsyncClient
        with patch.object(
            store_images.httpx,
            "AsyncClient",
            side_effect=lambda *args, **kwargs: real_async_client(
                *args, transport=transport, **kwargs
            ),
        ):
            data_url = await store_images._download_image_to_base64(
                "https://example.com/download?id=123",
                need_anti_harmony=True,
            )
        self.assertIsNotNone(data_url)
        self.assertTrue(data_url.startswith("data:image/gif;base64,"))
        decoded = base64.b64decode(data_url.split(",", 1)[1])
        self.assertEqual(decoded, gif_bytes)
        with Image.open(BytesIO(decoded)) as img:
            self.assertEqual(img.format, "GIF")
            self.assertEqual(getattr(img, "n_frames", 1), 2)


if __name__ == "__main__":
    unittest.main()
