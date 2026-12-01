from collections.abc import Mapping
from importlib import import_module

from astrbot.api import AstrBotConfig, FunctionTool, ToolSet, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

# AstrBot has no public API for its native search tools, so two internal
# modules of the v4.30.0 agent runtime are used (see metadata.yaml for the
# version floor). They are imported lazily and every use is guarded: if a later
# release moves them, the plugin logs the problem and stops mounting instead of
# failing to load.
_TOOLS_MODULE = "astrbot.core.astr_agent_runtime.tools.web_search_tools"
_MOUNT_MODULE = "astrbot.core.astr_agent_runtime.main_agent.web_search"
_FRAMEWORK_PREFIX = "框架已挂载 · "


def _names(value: object) -> list[str]:
    """Return the distinct tool names of a saved list setting, in order."""
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(name for name in value if isinstance(name, str) and name))


def _search_enabled(profile: object) -> bool:
    """Return whether a framework profile runs the native agent with web search.

    Third-party runtimes (Dify, Coze, ...) also trigger ``on_llm_request`` but
    never execute AstrBot tools, so the runtime has to be checked as well.
    """
    if not isinstance(profile, Mapping):
        return False
    agent = profile.get("agent")
    settings = profile.get("provider_settings")
    return (
        isinstance(agent, Mapping)
        and isinstance(settings, Mapping)
        and agent.get("runtime") == "astrbot"
        and bool(settings.get("web_search"))
    )


class _NoPlatform:
    """Stand-in for the event argument of the framework's search registration.

    ``apply_web_search`` only asks it for the platform name, to decide whether
    WebChat citation instructions are needed. It is never dispatched as an event.
    """

    def get_platform_name(self) -> str:
        """Report no platform, so no citation instructions are produced."""
        return ""


class Main(Star):
    """Mount manually selected native search tools alongside the default engine."""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self._tools: dict[str, type[FunctionTool]] | None = None
        self._descriptions: dict[str, str] = {}
        self._reported: set[str] = set()

    async def initialize(self) -> None:
        """Fill the configuration choices once the plugin is loaded."""
        await self._refresh()

    def _report_once(self, key: str, message: str) -> None:
        """Log a discovery failure with its traceback, but only the first time.

        The refresh runs on every LLM request, so an internal API that has
        moved would otherwise print a traceback for every chat message.
        """
        if key not in self._reported:
            self._reported.add(key)
            logger.error(message, exc_info=True)

    def _native_tools(self) -> dict[str, type[FunctionTool]]:
        """Return the framework's search tool classes indexed by tool name.

        The classes cannot change while AstrBot is running, so the result is
        kept after the first successful lookup.
        """
        if self._tools is None:
            module = import_module(_TOOLS_MODULE)
            tools: dict[str, type[FunctionTool]] = {}
            descriptions: dict[str, str] = {}
            for item in vars(module).values():
                if (
                    isinstance(item, type)
                    and item.__module__ == module.__name__
                    and issubclass(item, FunctionTool)
                ):
                    sample = item()
                    tools[sample.name] = item
                    descriptions[sample.name] = sample.description or ""
            if not tools:
                raise RuntimeError(f"{_TOOLS_MODULE} 中没有找到搜索工具")
            self._tools, self._descriptions = tools, descriptions
        return self._tools

    def _framework_defaults(self, tools: Mapping[str, object]) -> set[str]:
        """Return the tools the framework mounts in every search-enabled profile.

        The framework's own registration is asked, so the plugin does not keep
        a second provider-to-tools table that could drift from it.
        """
        profiles = [
            profile
            for profile in self.context.astrbot_config_mgr.confs.values()
            if _search_enabled(profile)
        ]
        if not profiles:
            return set()
        apply_web_search = import_module(_MOUNT_MODULE).apply_web_search
        provided = set(tools)
        for profile in profiles:
            probe = ProviderRequest()
            apply_web_search(probe, profile["provider_settings"], _NoPlatform())
            mounted = probe.func_tool.tools if probe.func_tool else []
            provided &= {tool.name for tool in mounted}
        return provided

    async def _refresh(self) -> dict[str, type[FunctionTool]]:
        """Update the configuration choices and the framework-mounted marks.

        Returns:
            The native search tool classes by name, or an empty dict when the
            framework's tools cannot be found. Failures are logged, not raised,
            so neither plugin loading nor the LLM request is interrupted.
        """
        try:
            tools = self._native_tools()
        except Exception as exc:
            self._report_once(
                "tools", f"读取框架内置搜索工具失败，本插件暂不挂载工具: {exc}"
            )
            return {}

        previous = _names(self.config.get("_framework_tools"))
        try:
            provided = self._framework_defaults(tools)
        except Exception as exc:
            # The marks are informational only: keep the saved ones and go on,
            # the selected tools can still be mounted.
            self._report_once(
                "defaults",
                f"无法判断框架默认挂载的搜索工具，已勾选的工具仍会挂载: {exc}",
            )
            provided = set(previous)

        names = sorted(tools)
        schema = getattr(self.config, "schema", None)
        field = schema.get("tools") if isinstance(schema, Mapping) else None
        if isinstance(field, dict):
            field["options"] = names
            field["subtitles"] = [
                (_FRAMEWORK_PREFIX if name in provided else "")
                + self._descriptions[name]
                for name in names
            ]

        # The selection is global, so only tools every profile mounts are
        # marked. Marked tools stay checked even if the user unchecks them, and
        # are unchecked again once the framework stops mounting them.
        locked = sorted(provided)
        selected = [
            name
            for name in _names(self.config.get("tools"))
            if name not in previous and name not in provided
        ] + locked
        if selected != self.config.get("tools") or locked != self.config.get(
            "_framework_tools"
        ):
            self.config["tools"] = selected
            self.config["_framework_tools"] = locked
            try:
                await self.config.save_config_async()
            except Exception as exc:
                logger.warning(f"保存插件配置失败: {exc}", exc_info=True)
        return tools

    @filter.on_llm_request()
    async def mount_search_tools(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """Add the selected native tools that this request does not have yet.

        Args:
            event: Message whose session determines the framework configuration.
            req: Request whose tool pool receives the selected tools.
        """
        tools = await self._refresh()
        selected = [name for name in _names(self.config.get("tools")) if name in tools]
        if not selected:
            return

        try:
            profile = self.context.get_config(umo=event.unified_msg_origin)
        except Exception as exc:
            logger.warning(f"读取会话框架配置失败: {exc}", exc_info=True)
            return
        if not _search_enabled(profile):
            return

        # Sessions may use profiles with different default engines, so the
        # request's actual tool pool decides what is missing, not the marks.
        for name in selected:
            if req.func_tool is None:
                req.func_tool = ToolSet()
            elif req.func_tool.get_tool(name) is not None:
                continue
            # A new instance per request, as the framework does for its default
            # engine: nothing a hook changes on it can leak into other sessions.
            # The tool reads its API keys from the calling session when it runs.
            req.func_tool.add_tool(tools[name]())

    async def terminate(self) -> None:
        """Nothing to release; tools are only added per request."""
