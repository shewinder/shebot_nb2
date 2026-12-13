"""agent_loop 单元测试

覆盖：成功路径与注册表清理、并发 session_id 唯一性、API 未配置、
会话标志位、rehome_images 的映射/拷贝/降级和显式发送语法。

需要 nonebot.init()（agent_loop 依赖 hoshino 链），LLM 用 MockTransport 注入。

用法:
  cd /root/bot/shebot_nb2
  .venv/bin/python test/aichat/test_agent_loop.py
"""
import asyncio
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from dotenv import load_dotenv

_PROJECT_ROOT = Path(__file__).parent.parent.parent.resolve()
load_dotenv(str(_PROJECT_ROOT / ".env.prod"))

import nonebot  # noqa: E402
nonebot.init()

sys.path.insert(0, str(_PROJECT_ROOT))

import httpx  # noqa: E402

import hoshino.modules.aichat.aichat.agent_loop as agent_loop  # noqa: E402
from hoshino.modules.aichat.aichat.agent_loop import (  # noqa: E402
    AgentResult,
    AgentTask,
    rehome_images,
    run_agent_loop,
)
from hoshino.modules.aichat.aichat.chat_executor import ChatResult  # noqa: E402
from hoshino.modules.aichat.aichat.api import api_manager  # noqa: E402
from hoshino.modules.aichat.aichat.config import (  # noqa: E402
    ApiEndpoint,
    ApiEntry,
    Config,
    SubAgentProfile,
)
from hoshino.modules.aichat.aichat.infra import AppError, llm_gateway as lg  # noqa: E402
from hoshino.modules.aichat.aichat.session import Session, session_manager  # noqa: E402

conf = Config.get_instance('aichat')

_MOCK_BASE = "https://api.mock"
_OK_BODY = {
    "choices": [{"message": {"role": "assistant", "content": "子任务完成"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
}


def _install_mock_gateway() -> None:
    def handler(request):
        return httpx.Response(200, json=_OK_BODY, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    # 参数必须与 get_gateway 工厂比较逻辑一致（与 conf 默认值相同），否则会被判定过期重建
    lg._gateways[_MOCK_BASE] = lg.LLMGateway(
        _MOCK_BASE, "sk-test", client=client,
        max_retries=conf.llm_max_retries,
        connect_timeout=conf.llm_connect_timeout,
        read_timeout=conf.llm_read_timeout,
    )


class FakeImageStore:
    """内存假图库：entries 按标识符提供 data_url，list_all 返回列表"""

    def __init__(self, entries=None, list_entries=None):
        self.entries = entries or {}
        self.list_entries = list_entries or []

    def get_data_url(self, identifier):
        entry = self.entries.get(identifier)
        return entry["data_url"] if entry else None

    def get(self, identifier):
        entry = self.entries.get(identifier)
        if not entry:
            return None
        return SimpleNamespace(
            identifier=identifier,
            url=entry.get("url"),
            source=entry.get("source", "ai"),
            file_path=Path("x.png"),
        )

    def list_all(self):
        return self.list_entries

    def clear(self):
        pass


class TestRunAgentLoop(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _install_mock_gateway()
        self.api_cfg = {
            "api_base": _MOCK_BASE,
            "api_key": "sk-test",
            "model": "m1",
        }

    async def test_success_and_registry_cleanup(self):
        task = AgentTask(task="测试任务", system_prompt="你是测试子 Agent", user_id=1, api_config=self.api_cfg)
        result = await run_agent_loop(task)
        self.assertEqual(result.result.content, "子任务完成")
        self.assertTrue(result.session.session_id.startswith("agent_"))
        self.assertEqual(len(result.session.session_id.split("_")[-1]), 8)  # uuid hex8 后缀
        self.assertNotIn(result.session.session_id, session_manager.sessions)

    async def test_concurrent_unique_ids(self):
        async def one():
            task = AgentTask(task="并发", system_prompt="x", user_id=1, api_config=self.api_cfg)
            return await run_agent_loop(task)

        r1, r2 = await asyncio.gather(one(), one())
        self.assertNotEqual(r1.session.session_id, r2.session.session_id)
        self.assertNotIn(r1.session.session_id, session_manager.sessions)
        self.assertNotIn(r2.session.session_id, session_manager.sessions)

    async def test_api_unconfigured(self):
        with patch.object(agent_loop.api_manager, "get_api_config", return_value=None):
            task = AgentTask(task="任务", system_prompt="x", user_id=1)
            result = await run_agent_loop(task)
        self.assertIsInstance(result.result.error, AppError)
        self.assertEqual(result.result.error.code, "llm.unconfigured")
        self.assertNotIn(result.session.session_id, session_manager.sessions)

    async def test_session_flags(self):
        task = AgentTask(
            task="任务",
            system_prompt="x",
            user_id=1,
            api_config=self.api_cfg,
            blocked_tools=frozenset({"web_search"}),
            locked_tools=True,
            label="sub:test",
        )
        result = await run_agent_loop(task)
        self.assertEqual(result.session._blocked_tools, frozenset({"web_search"}))
        self.assertTrue(result.session._subagent_locked_tools)
        self.assertEqual(result.session.agent_label, "sub:test")


class TestAggregateApiModelSemantics(unittest.TestCase):
    def setUp(self):
        self.old_apis = conf.apis
        self.old_current_api = conf.current_api
        self.old_profiles = conf.subagent_profiles
        conf.apis = [
            ApiEntry(
                api="vision",
                model="vision-group",
                endpoints=[
                    ApiEndpoint(
                        name="local",
                        api_base="https://local",
                        api_key="local-key",
                        model="qwen3.8-27b",
                        supports_image=True,
                    ),
                    ApiEndpoint(
                        name="fallback",
                        api_base="https://fallback",
                        api_key="fallback-key",
                        model="kimi-k3",
                        supports_image=False,
                    ),
                ],
            ),
        ]
        conf.current_api = "vision"

    def tearDown(self):
        conf.apis = self.old_apis
        conf.current_api = self.old_current_api
        conf.subagent_profiles = self.old_profiles

    def test_group_model_is_read_only(self):
        entry = conf.get_api_by_name("vision")
        assert entry is not None
        with patch("hoshino.modules.aichat.aichat.api.save_plugin_config") as save:
            self.assertTrue(api_manager.is_current_api_group())
            self.assertEqual(api_manager.get_current_model(), "")
            self.assertFalse(api_manager.set_current_model("other-model"))

        self.assertEqual(entry.model, "vision-group")
        self.assertEqual(entry.endpoints[0].model, "qwen3.8-27b")
        save.assert_not_called()

    def test_single_endpoint_profile_overrides_media_flags(self) -> None:
        conf.apis = [ApiEntry(api="vision", supports_image=True)]
        conf.subagent_profiles = [SubAgentProfile(name="vision", supports_image=False, supports_video=True)]
        resolved = agent_loop._resolve_api_config("vision")
        self.assertTrue(resolved["endpoints"][0]["supports_video"])
        self.assertFalse(resolved["endpoints"][0]["supports_image"])

    def test_profile_model_does_not_override_group(self):
        conf.subagent_profiles = [
            SubAgentProfile(
                name="vision",
                api="vision",
                model="profile-model",
                supports_image=False,
            )
        ]
        with patch.object(api_manager, "get_api_config", return_value={"api": "main"}):
            resolved = agent_loop._resolve_api_config("vision")

        assert resolved is not None
        self.assertEqual(resolved["model"], "vision-group")
        self.assertEqual(resolved["endpoints"][0]["model"], "qwen3.8-27b")
        self.assertTrue(resolved["supports_image"])


class TestRehomeImages(unittest.IsolatedAsyncioTestCase):
    def _make_parent(self):
        parent = Session("parent_test_1", 1)
        parent._image_store = FakeImageStore()
        parent.store_ai_image = AsyncMock(return_value="<ai_image_50>")
        parent.store_user_image = AsyncMock(return_value="<user_image_50>")
        parent.store_ai_video_bytes = AsyncMock(return_value="<ai_video_50>")
        parent.store_user_video = AsyncMock(return_value="<user_video_50>")
        return parent

    def _make_child(self, entries=None, list_entries=None):
        child = Session("child_test_1", 1)
        child._image_store = FakeImageStore(entries, list_entries)
        return child

    async def test_mapping_hit_zero_copy(self):
        parent = self._make_parent()
        child = self._make_child({}, [])
        agent_result = AgentResult(
            result=ChatResult(content="看这张 <user_image_1>"),
            session=child,
            image_map={"<user_image_1>": "<user_image_2>"},
        )
        out = await rehome_images(agent_result, parent)
        self.assertEqual(out, "看这张 <user_image_2>")
        parent.store_user_image.assert_not_awaited()
        parent.store_ai_image.assert_not_awaited()

    async def test_copy_path(self):
        parent = self._make_parent()
        child = self._make_child({"<ai_image_1>": {"data_url": "data:image/png;base64,AA", "source": "ai"}}, [])
        agent_result = AgentResult(result=ChatResult(content="图 <ai_image_1>"), session=child)
        out = await rehome_images(agent_result, parent)
        self.assertEqual(out, "图 <ai_image_50>")
        parent.store_ai_image.assert_awaited_once()

    async def test_fallback_placeholder(self):
        parent = self._make_parent()
        child = self._make_child({}, [])
        agent_result = AgentResult(result=ChatResult(content="图 <ai_image_3>"), session=child)
        out = await rehome_images(agent_result, parent)
        self.assertEqual(out, "图 [图片]")
        parent.store_ai_image.assert_not_awaited()

    async def test_unreferenced_image_is_not_attached(self):
        parent = self._make_parent()
        img = SimpleNamespace(source="ai", identifier="<ai_image_7>", created_at=1.0)
        child = self._make_child(
            {"<ai_image_7>": {"data_url": "data:image/png;base64,BB", "source": "ai"}},
            [img],
        )
        agent_result = AgentResult(result=ChatResult(content="完成"), session=child)
        out = await rehome_images(agent_result, parent)
        self.assertEqual(out, "完成")

    async def test_explicit_send_marker_is_rehomed(self):
        parent = self._make_parent()
        child = self._make_child(
            {"<ai_image_1>": {"data_url": "data:image/png;base64,CC", "source": "ai"}}, []
        )
        agent_result = AgentResult(
            result=ChatResult(content="成品 [[send_image:ai_image_1]]"),
            session=child,
        )
        out = await rehome_images(agent_result, parent)
        self.assertEqual(out, "成品 [[send_image:ai_image_50]]")

    async def test_explicit_video_marker_is_rehomed(self):
        parent = self._make_parent()
        child = self._make_child()
        child.resolve_video_file = lambda identifier: Path("video.mp4")
        child._video_store = SimpleNamespace(
            get=lambda identifier: SimpleNamespace(source="ai", url=None)
        )
        agent_result = AgentResult(
            result=ChatResult(content="[[send_video:ai_video_1]]"),
            session=child,
        )
        with patch.object(Path, "read_bytes", return_value=b"video"):
            out = await rehome_images(agent_result, parent)
        self.assertEqual(out, "[[send_video:ai_video_50]]")
        parent.store_ai_video_bytes.assert_awaited_once_with(b"video")

    async def test_duplicate_references_are_copied_once(self):
        parent = self._make_parent()
        child = self._make_child(
            {"<ai_image_1>": {"data_url": "data:image/png;base64,DD", "source": "ai"}}, []
        )
        agent_result = AgentResult(
            result=ChatResult(content="<ai_image_1> [[send_image:ai_image_1]]"),
            session=child,
        )
        out = await rehome_images(agent_result, parent)
        self.assertEqual(out, "<ai_image_50> [[send_image:ai_image_50]]")
        parent.store_ai_image.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
