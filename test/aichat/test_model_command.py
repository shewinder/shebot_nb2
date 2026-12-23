"""commands/model.py 单元测试（聚合组查看当前具体模型）

用法:
  cd /root/bot/shebot_nb2
  .venv/bin/python test/aichat/test_model_command.py
"""
import sys
import time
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

from hoshino.modules.aichat.aichat.commands import model as model_cmd  # noqa: E402
from hoshino.modules.aichat.aichat.config import ApiEndpoint, ApiEntry, Config  # noqa: E402
from hoshino.modules.aichat.aichat.session import Session, session_manager  # noqa: E402

conf = Config.get_instance('aichat')


class TestCurrentModelGroupDisplay(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._old_apis = conf.apis
        self._old_current_api = conf.current_api
        self._old_profiles = conf.subagent_profiles
        self._old_timeout = conf.session_timeout
        self._old_sessions = dict(session_manager.sessions)

        session_manager.sessions.clear()
        conf.subagent_profiles = []
        conf.session_timeout = 3600
        conf.apis = [
            ApiEntry(
                api="chat",
                model="chat-group",
                endpoints=[
                    ApiEndpoint(
                        name="qwen38",
                        api_base="http://localhost:8001/v1",
                        api_key="k1",
                        model="qwen3.8-27b",
                    ),
                    ApiEndpoint(
                        name="deepseek",
                        api_base="https://api.deepseek.com",
                        api_key="k2",
                        model="deepseek-v4-flash",
                    ),
                ],
            ),
            ApiEntry(
                api="single",
                api_base="https://api.example.com/v1",
                api_key="k3",
                model="single-model-v1",
            ),
        ]
        conf.current_api = "chat"

    def tearDown(self):
        conf.apis = self._old_apis
        conf.current_api = self._old_current_api
        conf.subagent_profiles = self._old_profiles
        conf.session_timeout = self._old_timeout
        session_manager.sessions.clear()
        session_manager.sessions.update(self._old_sessions)

    async def _invoke(self, user_id: int, group_id=None) -> str:
        event = SimpleNamespace(user_id=user_id)
        if group_id is not None:
            event.group_id = group_id
        finish_mock = AsyncMock()
        with patch.object(model_cmd.current_model_cmd, "finish", finish_mock):
            await model_cmd.current_model(bot=SimpleNamespace(), event=event)
        finish_mock.assert_awaited_once()
        return finish_mock.await_args.args[0]

    async def test_group_shows_active_session_endpoint(self):
        sid = session_manager.get_session_id(10001, 20002)
        session = Session(sid, 10001, group_id=20002)
        session._llm_endpoint_indices["chat"] = 1
        session_manager.sessions[sid] = session

        output = await self._invoke(10001, 20002)

        self.assertIn("🤖 当前 API 厂商：chat（聚合组）", output)
        self.assertIn("💬 当前具体模型：deepseek - deepseek-v4-flash（本会话生效）", output)
        self.assertIn("  · qwen38 - qwen3.8-27b", output.splitlines())
        self.assertIn("  · deepseek - deepseek-v4-flash ★当前", output)

    async def test_group_without_session_shows_default_and_does_not_create_session(self):
        output = await self._invoke(10001, 20002)

        self.assertIn("🤖 当前 API 厂商：chat（聚合组）", output)
        self.assertIn("💬 当前具体模型：qwen38 - qwen3.8-27b（默认首选，本会话尚未调用）", output)
        self.assertIn("  · qwen38 - qwen3.8-27b（默认首选）", output)
        self.assertNotIn("★当前", output)
        self.assertEqual(session_manager.sessions, {})

    async def test_group_with_uncalled_session_shows_default(self):
        sid = session_manager.get_session_id(10001, None)
        session = Session(sid, 10001)
        session_manager.sessions[sid] = session

        output = await self._invoke(10001, None)

        self.assertIn("💬 当前具体模型：qwen38 - qwen3.8-27b（默认首选，本会话尚未调用）", output)
        self.assertIn("  · qwen38 - qwen3.8-27b（默认首选）", output)

    async def test_group_expired_session_falls_back_to_default(self):
        sid = session_manager.get_session_id(10001, 20002)
        session = Session(sid, 10001, group_id=20002)
        session._llm_endpoint_indices["chat"] = 1
        session.last_active = time.time() - 7200
        session_manager.sessions[sid] = session

        output = await self._invoke(10001, 20002)

        self.assertIn("💬 当前具体模型：qwen38 - qwen3.8-27b（默认首选，本会话尚未调用）", output)
        self.assertNotIn("★当前", output)

    async def test_group_out_of_range_index_falls_back_to_default(self):
        sid = session_manager.get_session_id(10001, 20002)
        session = Session(sid, 10001, group_id=20002)
        session._llm_endpoint_indices["chat"] = 99
        session_manager.sessions[sid] = session

        output = await self._invoke(10001, 20002)

        self.assertIn("💬 当前具体模型：qwen38 - qwen3.8-27b（默认首选，本会话尚未调用）", output)
        self.assertNotIn("★当前", output)

    async def test_group_isolates_group_and_private_sessions(self):
        group_sid = session_manager.get_session_id(10001, 20002)
        group_session = Session(group_sid, 10001, group_id=20002)
        group_session._llm_endpoint_indices["chat"] = 1
        session_manager.sessions[group_sid] = group_session

        private_output = await self._invoke(10001, None)
        group_output = await self._invoke(10001, 20002)

        self.assertIn("默认首选，本会话尚未调用", private_output)
        self.assertIn("deepseek - deepseek-v4-flash（本会话生效）", group_output)

    async def test_single_endpoint_api_display_unchanged(self):
        conf.current_api = "single"
        output = await self._invoke(10001, 20002)

        self.assertIn("🤖 当前 API 厂商：single", output)
        self.assertIn("💬 对话模型：single-model-v1", output)
        self.assertNotIn("聚合组", output)


if __name__ == "__main__":
    unittest.main()
