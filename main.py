"""Mount extra built-in web search tools next to AstrBot's default engine."""

import copy
from importlib import import_module
from types import ModuleType

from astrbot.api import AstrBotConfig, FunctionTool, ToolSet, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star

# AstrBot offers no public API for its built-in search tools, so two modules of
# the agent runtime introduced in v4.30.0 are used (metadata.yaml sets that
# floor). A later release may move them: they are imported when the plugin
# starts, and a failure is logged and only switches off what depends on them.
_TOOLS_MODULE = "astrbot.core.astr_agent_runtime.tools.web_search_tools"
_MOUNT_MODULE = "astrbot.core.astr_agent_runtime.main_agent.web_search"
_MOUNTED_MARK = "框架已挂载 · "


def _native_search_on(profile: dict) -> bool:
    """Return whether a framework profile runs AstrBot's own agent with web search.

    Both settings are read the way the framework reads them. Third-party
    runtimes (Dify, Coze, ...) also fire ``on_llm_request`` but ignore tools.
    """
    agent = profile.get("agent") or {}
    settings = profile.get("provider_settings") or {}
    return agent.get("runtime", "astrbot") == "astrbot" and bool(
        settings.get("web_search")
    )


class _NoEvent:
    """Passed where the framework's search registration expects the event.

    The registration only asks it for the platform name, to decide whether to
    return WebChat citation instructions; a probe wants none.
    """

    def get_platform_name(self) -> str:
        """Name no platform."""
        return ""


class Main(Star):
    """Let the user pick built-in search tools to mount besides the default engine."""

    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.config = config
        self._tools: dict[str, FunctionTool] = {}
        self._framework: ModuleType | None = None
        self._marked_providers: list[str] | None = None

    async def initialize(self) -> None:
        """Find the framework's search tools and list them on the settings page."""
        await self._migrate_selection()
        try:
            module = import_module(_TOOLS_MODULE)
            for item in vars(module).values():
                if (
                    isinstance(item, type)
                    and item.__module__ == module.__name__
                    and issubclass(item, FunctionTool)
                ):
                    tool = item()
                    self._tools[tool.name] = tool
            if not self._tools:
                raise LookupError(f"{_TOOLS_MODULE} 中没有搜索工具")
        except Exception as exc:
            self._tools.clear()
            logger.error(
                f"读取 AstrBot 内置搜索工具失败，本插件不会挂载任何工具。"
                f"当前 AstrBot 版本可能需要更新的插件版本：{exc}",
                exc_info=True,
            )
            return
        try:
            self._framework = import_module(_MOUNT_MODULE)
        except Exception as exc:
            self._stop_using_framework(exc)
        self._refresh_marks()
        logger.info(f"已读取 {len(self._tools)} 个 AstrBot 内置搜索工具。")

    async def _migrate_selection(self) -> None:
        """Uncheck the tools that versions before 1.2.0 checked automatically.

        Those versions checked the framework's own tools for the user and
        remembered them in ``_framework_tools``. Left checked, they would now
        stay mounted after the user switches the default engine.
        """
        automatic = self.config.get("_framework_tools")
        if not automatic:
            return
        self.config["tools"] = [
            name for name in self.config.get("tools") or [] if name not in automatic
        ]
        self.config["_framework_tools"] = []
        try:
            await self.config.save_config_async()
        except Exception as exc:
            logger.warning(
                f"保存插件配置失败，下次加载时会重新迁移：{exc}", exc_info=True
            )

    def _stop_using_framework(self, exc: Exception) -> None:
        """Give up on the framework's registration after it failed once.

        Only the marks and the citation instructions depend on it, so the
        selected tools are still mounted.
        """
        self._framework = None
        logger.warning(
            f"AstrBot 的搜索挂载逻辑与本插件预期不一致，已停用“框架已挂载”标记"
            f"和 WebChat 引用提示，已勾选的工具照常挂载：{exc}",
            exc_info=True,
        )

    def _refresh_marks(self) -> None:
        """Mark, on the settings page, the tools the framework mounts by itself.

        The selection applies to every profile, so a tool is marked only when
        all profiles with native search mount it. The framework's registration
        is asked which tools those are, so no provider-to-tools table is kept
        here. It is asked again only when the profiles' providers have changed.
        """
        mounted: set[str] = set()
        try:
            settings = [
                profile["provider_settings"]
                for profile in self.context.astrbot_config_mgr.confs.values()
                if _native_search_on(profile)
            ]
            providers = sorted(str(item.get("websearch_provider")) for item in settings)
            if providers == self._marked_providers:
                return
            self._marked_providers = providers
            if self._framework and settings:
                mounted = set(self._tools)
                for item in settings:
                    probe = ProviderRequest()
                    self._framework.apply_web_search(probe, item, _NoEvent())
                    mounted &= {tool.name for tool in probe.func_tool or ()}
        except Exception as exc:
            mounted = set()
            self._stop_using_framework(exc)

        names = sorted(self._tools)
        field = self.config.schema["tools"]
        field["options"] = names
        field["subtitles"] = [
            (_MOUNTED_MARK if name in mounted else "") + self._tools[name].description
            for name in names
        ]

    @filter.on_llm_request()
    async def mount_search_tools(
        self, event: AstrMessageEvent, req: ProviderRequest
    ) -> None:
        """Add the selected search tools that this request does not have yet.

        Args:
            event: Message whose session determines the framework profile.
            req: Request whose tool pool receives the selected tools.
        """
        if not self._tools:
            return
        if self._framework:
            self._refresh_marks()
        profile = self.context.get_config(umo=event.unified_msg_origin)
        if not _native_search_on(profile):
            return

        added = False
        for name in self.config.get("tools") or []:
            if not isinstance(name, str) or name not in self._tools:
                continue
            if req.func_tool is None:
                req.func_tool = ToolSet()
            if req.func_tool.get_tool(name) is None:
                # Creating a tool validates its schema, which takes several
                # milliseconds, so the one made at startup is copied instead.
                # Each request still owns its tool objects, like the ones the
                # framework mounts. API keys are read from the calling session
                # when the tool runs.
                req.func_tool.add_tool(copy.deepcopy(self._tools[name]))
                added = True
        if added and self._framework:
            # The framework decided on citation instructions before this hook
            # ran, from the tools it mounted itself. Ask again now that more
            # tools are present; nothing is returned when the instructions are
            # not needed or already in the prompt.
            try:
                instructions = self._framework._get_citation_instructions(event, req)
            except Exception as exc:
                self._stop_using_framework(exc)
            else:
                if instructions:
                    req.system_prompt = f"{req.system_prompt or ''}{instructions}"

    async def terminate(self) -> None:
        """Nothing to release; tools are only added to individual requests."""
