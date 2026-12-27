"""ChatExecutor - AI API 调用与工具执行编排

从 Session 中分离出来，负责：
- 调用 AI API（单次 + 多轮工具调用）
- 工具执行调度
- 将结果写回 Session
"""
import asyncio
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, TYPE_CHECKING

from loguru import logger
from pydantic import ValidationError

from .config import Config
from .infra import AppError, LLMError, get_gateway, sanitize
from .infra.metrics import metrics
from .tools.access import get_available_tools, get_tool_function, get_tool_info
from .tools.permission import check_permission, get_tool_permission
from .tools.registry import get_injectable_params, ok, fail
from hoshino.util import log_json, truncate_log

if TYPE_CHECKING:
    from .session import Session

conf = Config.get_instance('aichat')


@dataclass
class ChatResult:
    """聊天结果数据类"""
    content: Optional[str] = None
    reasoning_content: Optional[str] = None
    tool_results: List[Dict[str, Any]] = field(default_factory=list)
    error: Optional[AppError] = None
    usage: Optional[Dict[str, int]] = None


@dataclass
class APIResponse:
    """单次 LLM API 调用的类型化结果（替代裸 dict）"""
    content: Optional[str] = None
    reasoning_content: Optional[str] = None
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    finish_reason: str = ""
    # 从原始响应提取的完整 assistant 消息（含 tool_calls 原始结构），供写回历史
    assistant_message: Optional[Dict[str, Any]] = None
    usage: Optional[Dict[str, int]] = None
    error: Optional[AppError] = None


class ChatExecutor:
    """AI 对话执行器，编排 API 调用和工具执行"""

    def __init__(self, session: "Session"):
        self.session = session

    def _adapt_media(
        self, messages: List[Dict[str, Any]], endpoint: Dict[str, Any],
    ) -> List[Dict[str, Any]]:
        """为当前端点展开媒体引用，保留原始历史供后续工具轮次和故障转移。"""
        adapted = []
        for message in messages:
            content = message.get("content")
            if not isinstance(content, list):
                adapted.append(message)
                continue
            parts = []
            for part in content:
                kind = part.get("type") if isinstance(part, dict) else None
                if kind not in ("image_ref", "video_ref", "image_url", "video_url"):
                    parts.append(part)
                    continue
                media, source = kind.split("_")
                if not endpoint.get(f"supports_{media}"):
                    continue
                if source == "url":
                    # analyze_video 等工具的临时帧没有持久化引用。
                    parts.append(part)
                    continue
                resolve = (self.session.resolve_image_identifier if media == "image"
                           else self.session.resolve_video_identifier)
                url = resolve(part["id"])
                if url:
                    key = f"{media}_url"
                    parts.append({"type": key, key: {"url": url}})
                else:
                    parts.append({"type": "text", "text": f"{part['id']} 文件不可用"})
            adapted.append({**message, "content": parts or "媒体未提供"})
        return adapted

    @staticmethod
    def _get_endpoints(api_config: Dict[str, Any]) -> List[Dict[str, Any]]:
        """读取逻辑 API 的实际端点；兼容旧的单端点配置。"""
        endpoints = api_config.get("endpoints")
        if isinstance(endpoints, list) and endpoints:
            return [endpoint for endpoint in endpoints if isinstance(endpoint, dict)]
        return [api_config]

    def _endpoint_state_key(self, api_config: Dict[str, Any]) -> str:
        """为会话内端点游标生成逻辑 API 标识。"""
        return str(api_config.get("api") or api_config.get("api_base") or "default")

    def _get_endpoint_order(
        self,
        api_config: Dict[str, Any],
        endpoint_count: int,
    ) -> List[int]:
        """从会话上次成功端点开始尝试，并在失败后按顺序循环一遍。"""
        if endpoint_count <= 0:
            return []
        state = getattr(self.session, "_llm_endpoint_indices", {})
        current = state.get(self._endpoint_state_key(api_config), 0)
        if not isinstance(current, int) or not 0 <= current < endpoint_count:
            current = 0
        return [
            (current + offset) % endpoint_count
            for offset in range(endpoint_count)
        ]

    def _remember_endpoint(self, api_config: Dict[str, Any], index: int) -> None:
        """记录本次会话最后成功的端点。"""
        state = getattr(self.session, "_llm_endpoint_indices", None)
        if not isinstance(state, dict):
            state = {}
            self.session._llm_endpoint_indices = state
        state[self._endpoint_state_key(api_config)] = index

    @property
    def _tag(self) -> str:
        label = getattr(self.session, 'agent_label', 'main')
        return f"[Agent:{label}]"

    async def chat(
        self,
        api_config: Dict[str, Any],
        bot: Optional[Any] = None,
        event: Optional[Any] = None,
        on_content: Optional[Callable[[str], Any]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        max_rounds: Optional[int] = None,
        before_next_request: Optional[
            Callable[[], Awaitable[List[Dict[str, Any]]]]
        ] = None,
    ) -> "ChatResult":
        """执行对话调用，自动处理消息构建和工具获取

        Args:
            tools: 显式指定工具列表。None=自动获取全量工具，[]=无工具
            max_rounds: 最大工具调用轮数。None=使用配置默认值
        """
        image_flags = {bool(ep.get("supports_image")) for ep in self._get_endpoints(api_config)}
        messages = await self.session._build_messages_for_chat(
            event,
            supports_image=image_flags.pop() if len(image_flags) == 1 else None,
        )

        chat_context: Dict[str, Any] = {'session': self.session}
        if bot:
            chat_context['bot'] = bot
        if event:
            chat_context['event'] = event

        result = await self._chat_with_api(
            messages=messages,
            api_config=api_config,
            tools=tools,
            max_tool_rounds=max_rounds,
            context=chat_context,
            on_content=on_content,
            before_next_request=before_next_request,
        )

        if result.usage:
            prompt_tokens = result.usage.get("prompt_tokens", 0) or 0
            completion_tokens = result.usage.get("completion_tokens", 0) or 0
            if prompt_tokens > 0 or completion_tokens > 0:
                self.session.add_tokens(prompt_tokens, completion_tokens)

        return result

    async def _call_ai_api(
        self,
        messages: List[Dict[str, Any]],
        api_config: Dict[str, Any],
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> APIResponse:
        """单次 AI API 调用（经 LLMGateway：超时/重试/脱敏）"""
        if not api_config:
            logger.warning("AI API 未配置或密钥为空")
            return APIResponse(error=AppError("API 未配置", code="llm.unconfigured"))

        if not messages:
            logger.error("消息列表为空")
            return APIResponse(error=AppError("消息列表为空", code="llm.empty_messages"))

        endpoints = self._get_endpoints(api_config)
        last_error: Optional[AppError] = None
        for endpoint_index in self._get_endpoint_order(api_config, len(endpoints)):
            endpoint = endpoints[endpoint_index]
            if not endpoint.get("api_key"):
                last_error = AppError("API 未配置", code="llm.unconfigured")
                continue

            call_tools = tools or None
            if call_tools:
                logger.debug(f"启用 Tool Calling，工具数量: {len(call_tools)}")

            MAX_LOG_MESSAGES = 2
            total_msgs = len(messages)
            if total_msgs > MAX_LOG_MESSAGES:
                log_messages = [{"role": "system", "content": f"...[省略 {total_msgs - MAX_LOG_MESSAGES} 条历史消息]..."}] + messages[-MAX_LOG_MESSAGES:]
            else:
                log_messages = messages

            log_payload = {
                "model": endpoint["model"],
                "messages": sanitize(log_messages),
            }
            if "max_tokens" in endpoint:
                log_payload["max_tokens"] = endpoint["max_tokens"]
            if "temperature" in endpoint:
                log_payload["temperature"] = endpoint["temperature"]
            if call_tools:
                log_payload["tools_count"] = len(call_tools)

            endpoint_name = endpoint.get("name") or endpoint.get("model", "unknown")
            logger.info(f"{self._tag} 调用 AI API: endpoint={endpoint_name}, model={endpoint['model']}, Payload: {log_json(truncate_log(log_payload))}")

            gateway = get_gateway(
                endpoint["api_base"],
                endpoint["api_key"],
                max_retries=conf.llm_max_retries,
                connect_timeout=conf.llm_connect_timeout,
                read_timeout=conf.llm_read_timeout,
            )

            try:
                result = await gateway.chat(
                    self._adapt_media(messages, endpoint),
                    model=endpoint["model"],
                    tools=call_tools,
                    temperature=endpoint.get("temperature"),
                    max_tokens=endpoint.get("max_tokens"),
                )
            except LLMError as e:
                last_error = e
                logger.error(f"{self._tag} AI API 调用失败（{endpoint_name}），尝试组内下一个端点: {e}")
                continue

            self._remember_endpoint(api_config, endpoint_index)

            logger.info(f"{self._tag} AI API 响应: {log_json(sanitize(result.raw))}")

            assistant_message: Optional[Dict[str, Any]] = None
            if result.raw:
                choices = result.raw.get("choices") or []
                if choices:
                    assistant_message = choices[0].get("message")

            return APIResponse(
                content=result.content,
                reasoning_content=result.reasoning_content,
                tool_calls=result.tool_calls,
                finish_reason=result.finish_reason or "",
                assistant_message=assistant_message,
                usage=result.usage,
            )

        return APIResponse(error=last_error or AppError("API 不可用", code="llm.unavailable"))

    async def _execute_tool_call(
        self,
        tool_call: Dict[str, Any],
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """执行单个工具调用"""
        tool_id = tool_call.get("id", "")
        function_info = tool_call.get("function", {})
        function_name = function_info.get("name", "")
        arguments_str = function_info.get("arguments", "{}")

        logger.info(f"{self._tag} 执行工具: {function_name}, args: {truncate_log(arguments_str)}")

        try:
            arguments = json.loads(arguments_str)
        except json.JSONDecodeError:
            logger.error(f"工具参数解析失败: {arguments_str}")
            return self._tool_error(tool_id, "参数解析失败")

        tool_info = get_tool_info(function_name)
        tool_func = tool_info.function if tool_info is not None else get_tool_function(function_name)
        if not tool_func:
            logger.error(f"未找到工具: {function_name}")
            return self._tool_error(tool_id, f"未知工具: {function_name}")

        # 执行层权限校验：防模型幻觉调用未出现在 schema 中的工具名绕过
        level = get_tool_permission(function_name)
        session = context.get('session') if context else None
        has_perm, reason = check_permission(
            level,
            user_id=getattr(session, 'user_id', None) if session else None,
            event=context.get('event') if context else None,
        )
        if not has_perm:
            logger.warning(f"{self._tag} 工具权限拒绝: {function_name} (需要 {level})")
            return self._tool_error(tool_id, reason)

        injectable = get_injectable_params(tool_func)
        if context:
            for param_name, type_name in injectable.items():
                if param_name in arguments:
                    continue
                if type_name == 'Session':
                    arguments[param_name] = context.get('session')
                elif type_name == 'Bot':
                    arguments[param_name] = context.get('bot')
                elif type_name == 'Event':
                    arguments[param_name] = context.get('event')

        # Pydantic 输入模型：构造模型实例，参数类型/范围校验前置到工具入口
        if tool_info is not None and tool_info.input_model is not None:
            try:
                model_instance = tool_info.input_model.model_validate(arguments)
            except ValidationError as e:
                logger.warning(f"{self._tag} 工具参数校验失败: {function_name}: {e}")
                return self._tool_error(tool_id, f"参数校验失败: {e}")
            # 用模型实例替换原始参数字段，保留已注入的 session/bot/event
            for key in list(arguments.keys()):
                if key not in injectable:
                    arguments.pop(key)
            arguments[tool_info.input_param] = model_instance

        start = time.perf_counter()
        try:
            result = await asyncio.wait_for(
                tool_func(**arguments),
                timeout=conf.tool_timeout,
            )
        except asyncio.TimeoutError:
            metrics.record_tool_timeout()
            logger.error(f"{self._tag} 工具执行超时（>{conf.tool_timeout}s）: {function_name}")
            return self._tool_error(tool_id, f"工具执行超时: {function_name}")
        except Exception as e:
            logger.exception(f"工具执行失败: {e}")
            return self._tool_error(tool_id, str(e))
        metrics.record_tool_call((time.perf_counter() - start) * 1000)

        return await self._process_tool_result(tool_id, result)

    @staticmethod
    def _tool_error(tool_id: str, message: str) -> Dict[str, Any]:
        """构造标准的工具失败响应"""
        return {
            "tool_call_id": tool_id,
            "role": "tool",
            "content": json.dumps({"success": False, "error": message}, ensure_ascii=False),
        }

    async def _process_tool_result(
        self,
        tool_id: str,
        result: Dict[str, Any],
    ) -> Dict[str, Any]:
        """整形工具返回：MCP 图片管道 + base64 脱敏 + 标准 ok/fail 结构"""
        success = result.get("success", False)
        content = result.get("content", "")
        error = result.get("error")
        metadata = dict(result.get("metadata") or {})

        # MCP 图像自动管道
        images = result.get("images", [])
        if images:
            identifiers = []
            for img in images:
                if isinstance(img, str) and img.startswith("data:"):
                    try:
                        identifier = await self.session.store_ai_image(img)
                        identifiers.append(identifier)
                    except Exception:
                        logger.exception(f"自动存储 MCP 图像失败")
            if identifiers:
                send_hints = " ".join(
                    f"[[send_image:{ident.strip('<>')}]]" for ident in identifiers
                )
                notice = (
                    f"已自动保存工具返回的图片：{' '.join(identifiers)}"
                    f"（如需发送请使用 {send_hints}）"
                )
                content = f"{content}\n{notice}" if content else notice
                metadata["identifiers"] = identifiers

        # 简化日志中的 base64 图片数据
        if "data:image" in content:
            pattern = r'data:image/[^;]+;base64,[A-Za-z0-9+/=]{100,}'
            content = re.sub(
                pattern,
                lambda m: m.group(0)[:50] + "...[图片数据已省略]",
                content
            )

        content_for_ai = ok(content, metadata) if success else fail(content, error=error, metadata=metadata)

        return {
            "tool_call_id": tool_id,
            "role": "tool",
            "content": json.dumps(content_for_ai, ensure_ascii=False),
        }

    async def _chat_with_api(
        self,
        messages: List[Dict[str, Any]],
        api_config: Dict[str, Any],
        tools: Optional[List[Dict[str, Any]]] = None,
        max_tool_rounds: Optional[int] = None,
        context: Optional[Dict[str, Any]] = None,
        on_content: Optional[Callable[[str], Any]] = None,
        before_next_request: Optional[
            Callable[[], Awaitable[List[Dict[str, Any]]]]
        ] = None,
    ) -> "ChatResult":
        """与 AI API 进行对话，支持多轮工具调用"""
        if max_tool_rounds is None:
            max_tool_rounds = conf.max_tool_rounds

        auto_tools = tools is None
        if auto_tools:
            tools = await get_available_tools(session=self.session)
        if not tools:
            resp = await self._call_ai_api(messages, api_config, tools=None)
            return ChatResult(
                content=resp.content,
                reasoning_content=resp.reasoning_content,
                error=resp.error,
                usage=resp.usage,
            )

        current_messages = messages.copy()
        all_tool_results = []
        total_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        for round_num in range(max_tool_rounds):
            logger.debug(f"{self._tag} Tool calling 第 {round_num + 1} 轮")

            if round_num > 0 and auto_tools and not getattr(self.session, '_subagent_locked_tools', False):
                tools = await get_available_tools(session=self.session)
                logger.debug(f"{self._tag} [MCP] 第 {round_num + 1} 轮重新获取工具，共 {len(tools) if tools else 0} 个")

            resp = await self._call_ai_api(current_messages, api_config, tools=tools)

            if resp.usage and isinstance(resp.usage, dict):
                total_usage["prompt_tokens"] += resp.usage.get("prompt_tokens", 0) or 0
                total_usage["completion_tokens"] += resp.usage.get("completion_tokens", 0) or 0
                total_usage["total_tokens"] += resp.usage.get("total_tokens", 0) or 0

            if resp.error:
                return ChatResult(
                    error=resp.error,
                    tool_results=all_tool_results,
                    usage=total_usage if total_usage["total_tokens"] > 0 else None,
                )

            if not resp.tool_calls:
                return ChatResult(
                    content=resp.content,
                    reasoning_content=resp.reasoning_content,
                    tool_results=all_tool_results,
                    usage=total_usage if total_usage["total_tokens"] > 0 else None,
                )

            if resp.content and on_content:
                await on_content(resp.content)

            assistant_message = resp.assistant_message or {}
            current_messages.append(assistant_message)
            self.session.add_raw_message(assistant_message)

            # 并行执行所有独立工具调用
            async def _run_one(tc):
                return tc, await self._execute_tool_call(tc, context=context)

            results = await asyncio.gather(*[_run_one(tc) for tc in resp.tool_calls])

            for tool_call, tool_result in results:
                all_tool_results.append({
                    "tool_call": tool_call,
                    "result": tool_result
                })
                current_messages.append(tool_result)
                self.session.add_raw_message(tool_result)

                try:
                    parsed_content = json.loads(tool_result['content'])
                    metadata = parsed_content.get('metadata', {})
                    if metadata:
                        logger.info(f"工具调用 stdout:\n{metadata.get('stdout', '')}")
                        if metadata.get('stderr'):
                            logger.info(f"工具调用 stderr:\n{metadata['stderr']}")
                except Exception:
                    pass
                logger.info(f"{self._tag} 工具调用结果: {truncate_log(tool_result['content'])}")

            if before_next_request and round_num + 1 < max_tool_rounds:
                inserted_messages = await before_next_request()
                if inserted_messages:
                    current_messages.extend(inserted_messages)
                    logger.info(
                        f"{self._tag} 运行时插入 {len(inserted_messages)} 条消息，"
                        "将在下一次 LLM 请求生效"
                    )

        logger.warning(f"达到最大工具调用轮数限制: {max_tool_rounds}")
        return ChatResult(
            content="工具调用次数过多，请简化请求",
            error=AppError("达到最大工具调用轮数限制", code="agent.max_rounds"),
            tool_results=all_tool_results,
            usage=total_usage if total_usage["total_tokens"] > 0 else None,
        )
