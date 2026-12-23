"""API/模型/子 Agent 配置命令"""
from typing import List, Optional, Tuple

from hoshino import Bot, Event
from hoshino.config import save_plugin_config
from hoshino.permission import SUPERUSER
from hoshino.typing import T_State

from ..api import api_manager
from ..config import ApiEntry, Config, SubAgentProfile
from ..service import sv
from ..session import session_manager

conf = Config.get_instance('aichat')


def _is_api_group(entry: Optional[ApiEntry]) -> bool:
    """判断 API 是否配置了实际端点列表。"""
    return bool(entry and entry.endpoints)


def _api_model_label(entry: ApiEntry) -> str:
    """生成 API 列表中的模型说明，避免把组首端点误显示为组模型。"""
    if _is_api_group(entry):
        return f"聚合组（{len(entry.endpoints)} 个端点）"
    return f"模型: {entry.model}"


def _endpoint_lines(
    entry: ApiEntry,
    indent: str = "   ",
    active_index: Optional[int] = None,
    default_first: bool = False,
) -> List[str]:
    """生成聚合组端点说明。"""
    lines: List[str] = []
    for idx, endpoint in enumerate(entry.endpoints):
        name = endpoint.name or f"端点{idx + 1}"
        model = endpoint.model or "(未设置模型)"
        suffix = ""
        if active_index is not None and idx == active_index:
            suffix = " ★当前"
        elif active_index is None and default_first and idx == 0:
            suffix = "（默认首选）"
        lines.append(f"{indent}· {name} - {model}{suffix}")
    return lines


def _get_session_group_endpoint(
    entry: ApiEntry,
    user_id: int,
    group_id: Optional[int],
) -> Tuple[int, bool]:
    """读取当前会话运行态中聚合组生效的端点索引（只读，不创建/加载会话）。"""
    session_id = session_manager.get_session_id(user_id, group_id)
    session = session_manager.sessions.get(session_id)
    if session is not None and not session.is_expired():
        state = getattr(session, "_llm_endpoint_indices", None)
        if isinstance(state, dict):
            # 与 ChatExecutor._endpoint_state_key 保持一致
            key = str(entry.api or entry.api_base or "default")
            idx = state.get(key)
            if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(entry.endpoints):
                return idx, True
    return 0, False


def _profile_api_entry(profile: SubAgentProfile) -> Optional[ApiEntry]:
    """解析子 Agent 实际使用的 API；空 api 表示继承当前 API。"""
    api_name = profile.api or api_manager.get_current_api()
    return conf.get_api_by_name(api_name)


def _group_model_switch_message(api_name: str, entry: ApiEntry) -> str:
    """说明聚合组不能通过模型命令修改。"""
    return (
        f"当前 API「{api_name}」是聚合组，不支持切换模型。\n"
        f"模型由 endpoints 中的端点配置决定（共 {len(entry.endpoints)} 个）。\n"
        "请直接修改配置文件中对应的 endpoints[].model。"
    )

switch_api_cmd = sv.on_command('切换API', aliases=('切换厂商', '选择API', '切换api'), permission=SUPERUSER, only_group=False)


@switch_api_cmd.handle()
async def switch_api(bot: Bot, event: Event):
    args = str(event.message).strip().split(maxsplit=1)
    apis = conf.get_apis()
    if not apis:
        await switch_api_cmd.finish("未配置任何 API 厂商，请联系管理员在 config/aichat.json 中配置 apis")
        return

    current_api = api_manager.get_current_api()

    if len(args) < 2:
        lines = ["可用 API 厂商："]
        for i, a in enumerate(apis, 1):
            mark = " (当前)" if a.api == current_api else ""
            lines.append(f"{i}. {a.api}{mark} - {_api_model_label(a)}")
            if _is_api_group(a):
                lines.extend(_endpoint_lines(a))
        lines.append("\n请使用「切换API 厂商名」切换")
        await switch_api_cmd.finish("\n".join(lines))
        return

    api_input = args[1].strip()

    target = None
    for a in apis:
        if a.api.lower() == api_input.lower():
            target = a
            break

    if not target:
        try:
            idx = int(api_input) - 1
            if 0 <= idx < len(apis):
                target = apis[idx]
        except ValueError:
            pass

    if not target:
        await switch_api_cmd.finish(f"未找到 API 厂商「{api_input}」，请检查名称或使用序号")
        return

    api_manager.set_current_api(target.api)
    if _is_api_group(target):
        lines = [
            f"已切换 API 厂商为：{target.api}",
            "当前为聚合组，模型由组内端点按顺序自动选择：",
        ]
        lines.extend(_endpoint_lines(target, indent="  "))
        await switch_api_cmd.finish("\n".join(lines))
        return
    await switch_api_cmd.finish(f"已切换 API 厂商为：{target.api}\n当前模型：{target.model}")


switch_model_cmd = sv.on_command('切换模型', aliases=('选择模型', '设置模型'), permission=SUPERUSER, only_group=False)


@switch_model_cmd.handle()
async def switch_model_handle(bot: Bot, event: Event, state: T_State):
    args: List[str] = str(event.message).strip().split(maxsplit=1)

    current_api: str = api_manager.get_current_api()
    current_entry = conf.get_api_by_name(current_api)
    if _is_api_group(current_entry):
        await switch_model_cmd.finish(_group_model_switch_message(current_api, current_entry))
        return

    old_model: str = api_manager.get_current_model()

    if len(args) >= 2:
        target_model: str = args[1].strip()
        if api_manager.set_current_model(target_model):
            await switch_model_cmd.finish(f"已切换模型：{old_model} → {target_model}\n当前 API 厂商：{current_api}")
        else:
            await switch_model_cmd.finish("切换模型失败")
        return

    state['current_api'] = current_api
    state['old_model'] = old_model
    await switch_model_cmd.send(f"当前 API 厂商：{current_api}\n当前模型：{old_model}\n请发送要切换的模型名称")


@switch_model_cmd.got('model_name')
async def switch_model_got(bot: Bot, event: Event, state: T_State):
    model_name: str = str(state['model_name']).strip()

    if model_name in ['取消', 'cancel', 'q']:
        await switch_model_cmd.finish("已取消切换模型")
        return

    current_api: str = api_manager.get_current_api()
    old_model: str = state.get('old_model', '')
    current_entry = conf.get_api_by_name(current_api)
    if _is_api_group(current_entry):
        await switch_model_cmd.finish(_group_model_switch_message(current_api, current_entry))
        return

    if api_manager.set_current_model(model_name):
        await switch_model_cmd.finish(f"已切换模型：{old_model} → {model_name}\n当前 API 厂商：{current_api}")
    else:
        await switch_model_cmd.finish("切换模型失败")


search_model_cmd = sv.on_command('搜索模型', aliases=('查找模型', '模型列表'), only_group=False)


@search_model_cmd.handle()
async def search_model_handle(bot: Bot, event: Event):
    args: List[str] = str(event.message).strip().split(maxsplit=1)
    keyword: Optional[str] = args[1].strip().lower() if len(args) >= 2 else None

    current_api: str = api_manager.get_current_api()
    current_model: str = api_manager.get_current_model()
    current_entry = conf.get_api_by_name(current_api)

    if _is_api_group(current_entry):
        endpoint_items = [
            (endpoint.name or f"端点{index}", endpoint.model)
            for index, endpoint in enumerate(current_entry.endpoints, 1)
        ]
        if keyword:
            endpoint_items = [
                item for item in endpoint_items if keyword in (item[1] or "").lower()
            ]
        if not endpoint_items:
            await search_model_cmd.finish(
                f"未找到包含「{keyword}」的端点模型\n当前 API 厂商：{current_api}"
            )
            return

        prefix: str = f"包含「{keyword}」的" if keyword else ""
        lines: List[str] = [
            f"{current_api} {prefix}端点模型（共 {len(endpoint_items)} 个）："
        ]
        for index, (name, model) in enumerate(endpoint_items[:30], 1):
            lines.append(f"{index}. {name} - {model or '(未设置模型)'}")
        if len(endpoint_items) > 30:
            lines.append(f"... 还有 {len(endpoint_items) - 30} 个端点")
        lines.append("\n聚合组不支持通过「切换模型」修改模型，请编辑 endpoints[].model")
        await search_model_cmd.finish("\n".join(lines))
        return

    models: List[str] = await api_manager.get_available_models()
    if not models:
        await search_model_cmd.finish(f"无法获取 {current_api} 的模型列表")
        return

    filtered_models: List[str] = models
    if keyword:
        filtered_models = [m for m in models if keyword in m.lower()]

    if not filtered_models:
        await search_model_cmd.finish(f"未找到包含「{keyword}」的模型\n当前 API 厂商：{current_api}")
        return

    prefix: str = f"包含「{keyword}」的" if keyword else ""
    lines: List[str] = [f"{current_api} {prefix}模型（共 {len(filtered_models)} 个）："]

    display_models: List[str] = filtered_models[:30]
    for i, m in enumerate(display_models, 1):
        mark: str = " ★当前" if m == current_model else ""
        lines.append(f"{i}. {m}{mark}")

    if len(filtered_models) > 30:
        lines.append(f"... 还有 {len(filtered_models) - 30} 个模型")

    lines.append(f"\n当前模型：{current_model}")
    lines.append("使用「切换模型 <模型名>」进行切换")

    await search_model_cmd.finish("\n".join(lines))


current_model_cmd = sv.on_command('当前模型', aliases=('查看模型', '当前大模型'), only_group=False)


@current_model_cmd.handle()
async def current_model(bot: Bot, event: Event):
    api_name = api_manager.get_current_api()
    entry = conf.get_api_by_name(api_name)
    user_id = event.user_id
    group_id = getattr(event, 'group_id', None)

    if _is_api_group(entry):
        active_idx, has_recorded = _get_session_group_endpoint(entry, user_id, group_id)
        active_ep = entry.endpoints[active_idx]
        ep_name = active_ep.name or f"端点{active_idx + 1}"
        ep_model = active_ep.model or "(未设置模型)"
        status_note = "本会话生效" if has_recorded else "默认首选，本会话尚未调用"
        lines = [
            f"🤖 当前 API 厂商：{api_name}（聚合组）",
            f"💬 当前具体模型：{ep_name} - {ep_model}（{status_note}）",
            f"📋 端点顺序（共 {len(entry.endpoints)} 个）：",
        ]
        lines.extend(
            _endpoint_lines(
                entry,
                indent="  ",
                active_index=active_idx if has_recorded else None,
                default_first=not has_recorded,
            )
        )
    else:
        model_name = api_manager.get_current_model()
        lines = [
            f"🤖 当前 API 厂商：{api_name}",
            f"💬 对话模型：{model_name}",
        ]

    if conf.subagent_profiles:
        lines.append(f"\n📦 子 Agent 模型配置：")
        for p in conf.subagent_profiles:
            profile_entry = _profile_api_entry(p)
            if _is_api_group(profile_entry):
                model_display = f"自动选择（聚合组，{len(profile_entry.endpoints)} 个端点）"
            else:
                model_display = p.model
                if not model_display and p.api:
                    model_display = profile_entry.model if profile_entry else "默认"
            mm = ("🖼️" if p.supports_image else "") + ("🎬" if p.supports_video else "")
            lines.append(f"  · {p.name}: {model_display} ({p.api}) {mm}")

    await current_model_cmd.finish("\n".join(lines))


subapi_cmd = sv.on_command('切换subapi', permission=SUPERUSER, only_group=False)


@subapi_cmd.handle()
async def subapi(bot: Bot, event: Event):
    """切换子Agent的API厂商"""
    if not conf.subagent_profiles:
        await subapi_cmd.finish("当前没有子Agent 配置")

    args = str(event.message).strip().split(maxsplit=2)
    apis = conf.get_apis()

    if len(args) < 2:
        # 无参数：列出所有 profile 及当前 API
        lines = ["📦 子Agent 配置："]
        for p in conf.subagent_profiles:
            lines.append(f"  · {p.name}: API={p.api or '(继承主API)'}")
        lines.append(f"\n使用「切换subapi <name> [api]」切换")
        await subapi_cmd.finish("\n".join(lines))
        return

    name = args[1].strip()

    # 查找 profile
    target = None
    for p in conf.subagent_profiles:
        if p.name == name:
            target = p
            break

    if not target:
        available = ", ".join(p.name for p in conf.subagent_profiles)
        await subapi_cmd.finish(f"未找到名为 '{name}' 的子Agent 配置\n当前可用：{available}")
        return

    if len(args) < 3:
        # 只给了 name：列出可选 API
        lines = [f"子Agent「{name}」当前 API：{target.api or '(继承主API)'}"]
        lines.append(f"\n可用 API 厂商：")
        for i, a in enumerate(apis, 1):
            mark = " ★当前" if a.api == target.api else ""
            lines.append(f"  {i}. {a.api}{mark} - {_api_model_label(a)}")
            if _is_api_group(a):
                lines.extend(_endpoint_lines(a, indent="     "))
        lines.append(f"\n使用「切换subapi {name} <api>」切换")
        await subapi_cmd.finish("\n".join(lines))
        return

    api_input = args[2].strip()

    # 校验厂商
    entry = None
    for a in apis:
        if a.api.lower() == api_input.lower():
            entry = a
            break

    if not entry:
        try:
            idx = int(api_input) - 1
            if 0 <= idx < len(apis):
                entry = apis[idx]
        except ValueError:
            pass

    if not entry:
        available = ", ".join(a.api for a in apis)
        await subapi_cmd.finish(f"未找到 API 厂商「{api_input}」\n可用：{available}")
        return

    old_api = target.api
    target.api = entry.api
    # 聚合组不提供可覆盖的单一模型，清除旧值避免命令行显示造成误解。
    target.model = "" if _is_api_group(entry) else entry.model

    save_plugin_config("aichat", conf)

    if _is_api_group(entry):
        lines = [
            f"子Agent「{name}」API 已切换：{old_api or '(默认)'} → {entry.api}",
            "当前为聚合组，模型由组内端点按顺序自动选择：",
        ]
        lines.extend(_endpoint_lines(entry, indent="  "))
        await subapi_cmd.finish("\n".join(lines))
        return
    await subapi_cmd.finish(
        f"子Agent「{name}」API 已切换：{old_api or '(默认)'} → {entry.api}\n"
        f"模型自动切换为：{entry.model}"
    )


submodel_cmd = sv.on_command('切换submodel', permission=SUPERUSER, only_group=False)


@submodel_cmd.handle()
async def submodel_handle(bot: Bot, event: Event, state: T_State):
    """切换子Agent的模型"""
    if not conf.subagent_profiles:
        await submodel_cmd.finish("当前没有子Agent 配置")

    args = str(event.message).strip().split(maxsplit=2)

    if len(args) < 2:
        lines = ["📦 子Agent 配置："]
        for p in conf.subagent_profiles:
            entry = _profile_api_entry(p)
            if _is_api_group(entry):
                model_display = f"自动选择（聚合组，{len(entry.endpoints)} 个端点）"
            else:
                model_display = p.model
                if not model_display and p.api:
                    model_display = f"(继承: {entry.model})" if entry else "(继承主API)"
                elif not model_display:
                    model_display = "(继承主API)"
            lines.append(f"  · {p.name}: {model_display}")
        lines.append(f"\n使用「切换submodel <name> [model]」切换")
        await submodel_cmd.finish("\n".join(lines))
        return

    name = args[1].strip()

    target = None
    for p in conf.subagent_profiles:
        if p.name == name:
            target = p
            break

    if not target:
        available = ", ".join(p.name for p in conf.subagent_profiles)
        await submodel_cmd.finish(f"未找到名为 '{name}' 的子Agent 配置\n当前可用：{available}")
        return

    profile_entry = _profile_api_entry(target)
    if _is_api_group(profile_entry):
        await submodel_cmd.finish(
            f"子Agent「{name}」使用的是聚合 API「{profile_entry.api}」，不支持单独切换模型。\n"
            "模型由 endpoints 中的端点配置决定，请直接修改对应配置。"
        )
        return

    if len(args) >= 3:
        # 有 model 参数：直接设置
        model_name = args[2].strip()
        old_model = target.model or "(继承)"
        target.model = model_name

        save_plugin_config("aichat", conf)

        await submodel_cmd.finish(f"子Agent「{name}」模型已切换：{old_model} → {model_name}")
        return

    # 无 model 参数：进入交互流程
    state['sub_name'] = name
    current = target.model
    if not current and target.api:
        entry = conf.get_api_by_name(target.api)
        current = entry.model if entry else "(继承主API)"
    elif not current:
        current = "(继承主API)"
    await submodel_cmd.send(f"子Agent「{name}」当前模型：{current}\n请发送要切换的模型名称（发送「取消」退出）")


@submodel_cmd.got('model_name')
async def submodel_got(bot: Bot, event: Event, state: T_State):
    model_name: str = str(state['model_name']).strip()

    if model_name in ['取消', 'cancel', 'q']:
        await submodel_cmd.finish("已取消")

    name = state.get('sub_name', '')

    target = None
    for p in conf.subagent_profiles:
        if p.name == name:
            target = p
            break

    if not target:
        await submodel_cmd.finish("配置已变更，请重新操作")

    profile_entry = _profile_api_entry(target)
    if _is_api_group(profile_entry):
        await submodel_cmd.finish(
            f"子Agent「{name}」使用的是聚合 API「{profile_entry.api}」，不支持单独切换模型。\n"
            "模型由 endpoints 中的端点配置决定，请直接修改对应配置。"
        )

    old_model = target.model or "(继承)"
    target.model = model_name

    save_plugin_config("aichat", conf)

    await submodel_cmd.finish(f"子Agent「{name}」模型已切换：{old_model} → {model_name}")
