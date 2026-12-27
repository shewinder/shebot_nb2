"""chat_executor 单元测试（执行层权限校验 + 工具兜底超时）

用法:
  cd /root/bot/shebot_nb2
  .venv/bin/python test/aichat/test_executor.py
"""
import asyncio
import json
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

from hoshino.modules.aichat.aichat.chat_executor import ChatExecutor  # noqa: E402
from hoshino.modules.aichat.aichat.config import Config  # noqa: E402
from hoshino.modules.aichat.aichat.infra.errors import LLMTimeoutError  # noqa: E402
from hoshino.modules.aichat.aichat.infra.llm_gateway import LLMResult  # noqa: E402
from hoshino.modules.aichat.aichat.mcp.tool_bridge import MCPToolBridge  # noqa: E402
from hoshino.modules.aichat.aichat.session import Session  # noqa: E402
from hoshino.modules.aichat.aichat.tools import permission  # noqa: E402
from hoshino.modules.aichat.aichat.tools.registry import ok, tool_registry  # noqa: E402

conf = Config.get_instance('aichat')


def _register_tool(name: str, func):
    tool_registry.register(
        name=name,
        description="测试工具",
        parameters={"type": "object", "properties": {}},
    )(func)


class TestExecutorPermission(unittest.IsolatedAsyncioTestCase):
    async def test_permission_denied_at_execution(self):
        old = conf.tool_permissions
        conf.tool_permissions = {"web_search": "SUPERUSER"}
        try:
            with patch.object(permission, "_get_superusers", return_value={10001}):
                session = Session("exec_perm_1", 99999)
                executor = ChatExecutor(session)
                tool_call = {
                    "id": "call_1",
                    "function": {"name": "web_search", "arguments": json.dumps({"query": "x"})},
                }
                result = await executor._execute_tool_call(tool_call, context={"session": session})
                parsed = json.loads(result["content"])
                self.assertFalse(parsed["success"])
                self.assertIn("超级用户", parsed["error"])
        finally:
            conf.tool_permissions = old

    async def test_superuser_allowed(self):
        old = conf.tool_permissions
        conf.tool_permissions = {"__test_passthrough__": "SUPERUSER"}
        try:
            with patch.object(permission, "_get_superusers", return_value={10001}):

                async def tool():
                    return ok("通过")

                _register_tool("__test_passthrough__", tool)
                session = Session("exec_perm_2", 10001)
                executor = ChatExecutor(session)
                tool_call = {
                    "id": "call_2",
                    "function": {"name": "__test_passthrough__", "arguments": "{}"},
                }
                result = await executor._execute_tool_call(tool_call, context={"session": session})
                parsed = json.loads(result["content"])
                self.assertTrue(parsed["success"])
                self.assertEqual(parsed["content"], "通过")
        finally:
            conf.tool_permissions = old


class TestExecutorTimeout(unittest.IsolatedAsyncioTestCase):
    async def test_tool_timeout(self):
        async def slow_tool():
            await asyncio.sleep(5)
            return ok("done")

        _register_tool("__test_slow__", slow_tool)
        old_timeout = conf.tool_timeout
        conf.tool_timeout = 0.2
        try:
            session = Session("exec_timeout_1", 1)
            executor = ChatExecutor(session)
            tool_call = {
                "id": "call_3",
                "function": {"name": "__test_slow__", "arguments": "{}"},
            }
            result = await executor._execute_tool_call(tool_call, context={"session": session})
            parsed = json.loads(result["content"])
            self.assertFalse(parsed["success"])
            self.assertIn("超时", parsed["error"])
        finally:
            conf.tool_timeout = old_timeout


class TestEndpointGroup(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_removes_image_url_only_for_text_endpoint(self):
        class FakeGateway:
            def __init__(self, should_fail):
                self.should_fail = should_fail
                self.messages = None
                self.calls = 0

            async def chat(self, messages, **kwargs):
                self.messages = messages
                self.calls += 1
                if self.should_fail:
                    raise LLMTimeoutError("timeout")
                return LLMResult(content="ok", raw={"choices": [{"message": {"role": "assistant", "content": "ok"}}]})

        multimodal = FakeGateway(should_fail=True)
        text_only = FakeGateway(should_fail=False)

        def fake_get_gateway(api_base, api_key, **kwargs):
            return multimodal if api_base == "https://mm" else text_only

        messages = [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}},
                {"type": "text", "text": "describe"},
            ],
        }]
        api_config = {
            "api": "pool",
            "endpoints": [
                {"name": "mm", "api_base": "https://mm", "api_key": "k", "model": "vision", "supports_image": True},
                {"name": "text", "api_base": "https://text", "api_key": "k", "model": "text", "supports_image": False},
            ],
        }

        executor = ChatExecutor(Session("group_fallback", 1))
        with patch("hoshino.modules.aichat.aichat.chat_executor.get_gateway", side_effect=fake_get_gateway):
            result = await executor._call_ai_api(messages, api_config)
            second_result = await executor._call_ai_api(messages, api_config)

        self.assertEqual(result.content, "ok")
        self.assertEqual(second_result.content, "ok")
        self.assertEqual(messages[0]["content"][0]["type"], "image_url")
        self.assertEqual(text_only.messages[0]["content"], [{"type": "text", "text": "describe"}])
        self.assertEqual(multimodal.calls, 1)
        self.assertEqual(text_only.calls, 2)


class TestMCPImagePipeline(unittest.IsolatedAsyncioTestCase):
    async def test_process_tool_result_auto_stores_images_with_send_hint_and_metadata(self):
        session = Session("mcp_img_1", 1)
        session.store_ai_image = AsyncMock(side_effect=["<ai_image_1>", "<ai_image_2>"])
        executor = ChatExecutor(session)
        orig_meta = {"server_id": "shell", "tool_name": "exec"}

        msg = await executor._process_tool_result(
            "call_img",
            {
                "success": True,
                "content": "stdout ok",
                "images": ["data:image/png;base64,AAA", "data:image/png;base64,BBB"],
                "metadata": orig_meta,
            },
        )
        parsed = json.loads(msg["content"])

        self.assertTrue(parsed["success"])
        self.assertIn("stdout ok\n已自动保存工具返回的图片：<ai_image_1> <ai_image_2>", parsed["content"])
        self.assertIn("[[send_image:ai_image_1]] [[send_image:ai_image_2]]", parsed["content"])
        self.assertEqual(parsed["metadata"]["identifiers"], ["<ai_image_1>", "<ai_image_2>"])
        self.assertNotIn("identifiers", orig_meta)

    async def test_process_tool_result_empty_text_with_image_has_no_leading_newline(self):
        session = Session("mcp_img_2", 1)
        session.store_ai_image = AsyncMock(return_value="<ai_image_1>")
        executor = ChatExecutor(session)

        msg = await executor._process_tool_result(
            "call_dl",
            {
                "success": True,
                "content": "",
                "images": ["data:image/png;base64,AAA"],
                "metadata": {"server_id": "shell", "tool_name": "download"},
            },
        )
        parsed = json.loads(msg["content"])

        self.assertTrue(parsed["success"])
        self.assertEqual(
            parsed["content"],
            "已自动保存工具返回的图片：<ai_image_1>（如需发送请使用 [[send_image:ai_image_1]]）",
        )
        self.assertEqual(parsed["metadata"]["identifiers"], ["<ai_image_1>"])

    def test_mcp_metadata_summary_documents_auto_image_pipeline(self):
        fake_manager = SimpleNamespace(
            list_server_metadata=lambda: [
                {"id": "shell", "name": "Shell", "description": "容器命令执行", "enabled": True, "auto_trigger": True}
            ]
        )
        bridge = MCPToolBridge(fake_manager)
        summary = bridge.get_metadata_summary()

        self.assertIn("<ai_image_N>", summary)
        self.assertIn("[[send_image:ai_image_N]]", summary)
        self.assertIn("store_images", summary)


if __name__ == "__main__":
    unittest.main()
