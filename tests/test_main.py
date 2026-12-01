"""Offline tests for the plugin against the AstrBot v4.30.0 interfaces it uses.

The fixtures stand in for the framework modules, so neither AstrBot, provider
credentials nor network access are needed.
"""

import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

RUNTIME_TOOLS = "astrbot.core.astr_agent_runtime.tools.web_search_tools"
RUNTIME_SEARCH = "astrbot.core.astr_agent_runtime.main_agent.web_search"
PLUGIN_PATH = Path(__file__).resolve().parents[1] / "main.py"

# Default tools per provider, as registered by v4.30.0 main_agent/web_search.py.
PROVIDER_TOOLS = {
    "tavily": ("web_search_tavily", "tavily_extract_web_page"),
    "bocha": ("web_search_bocha",),
    "brave": ("web_search_brave",),
    "firecrawl": ("web_search_firecrawl", "firecrawl_extract_web_page"),
    "baidu_ai_search": ("web_search_baidu",),
    "exa": ("web_search_exa", "exa_get_contents"),
    "anysearch": ("web_search_anysearch",),
    "deepseek": ("web_search_deepseek", "deepseek_fetch_web_page"),
    "serpapi": (
        "web_search_serpapi",
        "news_search_serpapi",
        "image_search_serpapi",
        "finance_search_serpapi",
        "scholar_search_serpapi",
    ),
}
ALL_TOOL_NAMES = tuple(name for names in PROVIDER_TOOLS.values() for name in names)


class FakeTool:
    """The parts of FunctionTool the plugin reads."""

    name = ""
    description = "Native search tool"

    def __init__(self, name=None):
        if name is not None:
            self.name = name


class FakeToolSet:
    """The ToolSet operations the plugin and the registration helper use."""

    def __init__(self, tools=None):
        self.tools = list(tools or [])

    def add_tool(self, tool):
        self.tools = [item for item in self.tools if item.name != tool.name]
        self.tools.append(tool)

    def get_tool(self, name):
        return next((tool for tool in self.tools if tool.name == name), None)

    def names(self):
        return [tool.name for tool in self.tools]

    def __bool__(self):
        return bool(self.tools)


class FakeRequest:
    """A request with unrelated fields, to detect accidental rewrites."""

    def __init__(self, func_tool=None):
        self.func_tool = func_tool
        self.prompt = "question"
        self.system_prompt = "stable system prompt"
        self.contexts = [{"role": "user", "content": "history"}]
        self.conversation = object()


class FakeStar:
    """Accepts only the context, like the real base class is called."""

    def __init__(self, context):
        self.context = context


class FakeConfig(dict):
    """Plugin configuration with a schema and asynchronous saving."""

    def __init__(self, tools=None, framework_tools=None):
        super().__init__(
            tools=[] if tools is None else tools,
            _framework_tools=[] if framework_tools is None else framework_tools,
        )
        self.schema = {"tools": {"options": [], "subtitles": []}}
        self.save_config_async = AsyncMock(return_value=True)


def profile(provider="tavily", *, enabled=True, runtime="astrbot"):
    """Build a framework profile shaped like v4.30.0 DEFAULT_CONFIG."""
    return {
        "agent": {"runtime": runtime, "config": {}},
        "provider_settings": {"web_search": enabled, "websearch_provider": provider},
    }


def event(umo="platform:GroupMessage:group", platform="qq"):
    """Build an event with the fields the plugin and the helper read."""
    return SimpleNamespace(unified_msg_origin=umo, get_platform_name=lambda: platform)


def module(name, **members):
    """Create an importable fixture module."""
    result = ModuleType(name)
    result.__dict__.update(members)
    return result


def fixture_modules(layout, logger):
    """Build the framework modules; ``layout="missing"`` omits the runtime."""
    modules = {}
    for name in (
        "astrbot",
        "astrbot.api",
        "astrbot.core",
        "astrbot.core.astr_agent_runtime",
        "astrbot.core.astr_agent_runtime.tools",
        "astrbot.core.astr_agent_runtime.main_agent",
    ):
        modules[name] = module(name, __path__=[])
    modules["astrbot.api"].__dict__.update(
        AstrBotConfig=FakeConfig,
        FunctionTool=FakeTool,
        ToolSet=FakeToolSet,
        logger=logger,
    )
    modules["astrbot.api.event"] = module(
        "astrbot.api.event",
        AstrMessageEvent=SimpleNamespace,
        filter=SimpleNamespace(on_llm_request=lambda **kwargs: lambda func: func),
    )
    modules["astrbot.api.provider"] = module(
        "astrbot.api.provider", ProviderRequest=FakeRequest
    )
    modules["astrbot.api.star"] = module(
        "astrbot.api.star", Context=SimpleNamespace, Star=FakeStar
    )
    classes = {
        name: type(
            "Native" + name.title().replace("_", ""),
            (FakeTool,),
            {"name": name, "__module__": RUNTIME_TOOLS},
        )
        for name in ALL_TOOL_NAMES
    }
    if layout == "missing":
        modules[RUNTIME_TOOLS] = None
        modules[RUNTIME_SEARCH] = None
        return modules, classes

    tools_module = module(
        RUNTIME_TOOLS,
        FunctionTool=FakeTool,
        SearchResult=SimpleNamespace,
        # Imported into the module, but defined elsewhere: not a search tool.
        ImportedTool=type("ImportedTool", (FakeTool,), {"name": "imported_tool"}),
        # A second name for the same class must not produce a second option.
        Alias=classes["web_search_tavily"],
        **{tool_class.__name__: tool_class for tool_class in classes.values()},
    )
    modules[RUNTIME_TOOLS] = tools_module

    def apply_web_search(req, settings, source_event):
        if settings.get("web_search", False):
            if req.func_tool is None:
                req.func_tool = FakeToolSet()
            for name in PROVIDER_TOOLS.get(settings.get("websearch_provider"), ()):
                req.func_tool.add_tool(classes[name]())
        source_event.get_platform_name()
        return ""

    modules[RUNTIME_SEARCH] = module(
        RUNTIME_SEARCH, apply_web_search=Mock(side_effect=apply_web_search)
    )
    return modules, classes


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def load(self, layout="runtime", configs=None, selected=None, locked=None):
        self.logger = Mock()
        self.modules, self.classes = fixture_modules(layout, self.logger)
        patcher = patch.dict(sys.modules, self.modules)
        patcher.start()
        self.addCleanup(patcher.stop)
        spec = importlib.util.spec_from_file_location("plugin_under_test", PLUGIN_PATH)
        self.plugin_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.plugin_module)
        self.config = FakeConfig(selected, locked)
        self.profiles = configs if configs is not None else {"default": profile()}
        self.session_config = next(iter(self.profiles.values()))
        self.context = SimpleNamespace(
            astrbot_config_mgr=SimpleNamespace(confs=self.profiles),
            get_config=Mock(side_effect=lambda umo=None: self.session_config),
        )
        self.plugin = self.plugin_module.Main(self.context, self.config)

    async def start(self, **kwargs):
        self.load(**kwargs)
        await self.plugin.initialize()

    async def mount(self, func_tool=None):
        req = FakeRequest(func_tool)
        await self.plugin.mount_search_tools(event(), req)
        return req

    def native(self, *names):
        return FakeToolSet([self.classes[name]() for name in names])

    # Discovery and the configuration page

    async def test_constructor_does_no_discovery(self):
        self.load(selected=["web_search_exa"])
        self.modules[RUNTIME_SEARCH].apply_web_search.assert_not_called()
        self.assertEqual(self.config.schema["tools"]["options"], [])
        self.config.save_config_async.assert_not_awaited()

    async def test_initialize_lists_native_tools_and_marks_defaults(self):
        await self.start()
        field = self.config.schema["tools"]
        self.assertEqual(field["options"], sorted(ALL_TOOL_NAMES))
        marked = {
            name
            for name, subtitle in zip(field["options"], field["subtitles"])
            if subtitle.startswith("框架已挂载")
        }
        self.assertEqual(marked, set(PROVIDER_TOOLS["tavily"]))
        self.assertEqual(self.config["tools"], sorted(PROVIDER_TOOLS["tavily"]))
        self.assertEqual(
            self.config["_framework_tools"], sorted(PROVIDER_TOOLS["tavily"])
        )

    async def test_tool_classes_are_looked_up_once(self):
        await self.start(selected=["web_search_exa"])
        created = []
        exa = self.classes["web_search_exa"]
        exa.__init__ = lambda self: created.append(self)
        for _ in range(3):
            await self.mount()
        # One instance per mounted request, none for rediscovery.
        self.assertEqual(len(created), 3)

    async def test_every_default_provider_is_marked(self):
        await self.start()
        for provider, names in PROVIDER_TOOLS.items():
            with self.subTest(provider=provider):
                self.profiles["default"] = self.session_config = profile(provider)
                req = await self.mount(self.native(*names))
                self.assertEqual(self.config["_framework_tools"], sorted(names))
                self.assertEqual(req.func_tool.names(), list(names))

    async def test_profiles_with_different_engines_mark_nothing(self):
        await self.start(
            configs={"a": profile("tavily"), "b": profile("exa")},
            selected=["web_search_tavily", "web_search_exa"],
        )
        self.assertEqual(self.config["_framework_tools"], [])
        for provider in ("tavily", "exa"):
            with self.subTest(provider=provider):
                self.session_config = profile(provider)
                pool = self.native(PROVIDER_TOOLS[provider][0])
                original = pool.tools[0]
                req = await self.mount(pool)
                self.assertEqual(
                    set(req.func_tool.names()), {"web_search_tavily", "web_search_exa"}
                )
                self.assertIs(req.func_tool.get_tool(original.name), original)

    async def test_profiles_without_native_search_are_ignored_for_marks(self):
        await self.start(
            configs={
                "a": profile("tavily"),
                "off": profile("exa", enabled=False),
                "dify": profile("exa", runtime="dify"),
            }
        )
        self.assertEqual(
            self.config["_framework_tools"], sorted(PROVIDER_TOOLS["tavily"])
        )

    async def test_search_enabled_follows_the_native_runtime_settings(self):
        self.load()
        enabled = self.plugin_module._search_enabled
        self.assertTrue(enabled(profile()))
        self.assertFalse(enabled(profile(enabled=False)))
        self.assertFalse(enabled(profile(runtime="dify")))
        # The configuration shape used before v4.30.0 is not recognised.
        self.assertFalse(
            enabled(
                {
                    "agent_runner": {"runner_type": "local"},
                    "provider_settings": {"web_search": True},
                }
            )
        )
        for malformed in (None, [], {"agent": "astrbot", "provider_settings": {}}):
            self.assertFalse(enabled(malformed))

    # Selection handling

    async def test_unchecked_default_tool_is_checked_again(self):
        await self.start()
        self.config["tools"] = []
        await self.mount(self.native(*PROVIDER_TOOLS["tavily"]))
        self.assertEqual(self.config["tools"], sorted(PROVIDER_TOOLS["tavily"]))

    async def test_former_default_is_unchecked_when_the_engine_changes(self):
        await self.start(selected=["web_search_brave"])
        self.profiles["default"] = self.session_config = profile("exa")
        await self.mount(self.native(*PROVIDER_TOOLS["exa"]))
        self.assertEqual(
            self.config["tools"], ["web_search_brave", *sorted(PROVIDER_TOOLS["exa"])]
        )

    async def test_malformed_selection_is_normalised(self):
        await self.start(selected=["web_search_exa", "web_search_exa", None, {}, 42])
        self.assertEqual(
            self.config["tools"], ["web_search_exa", *sorted(PROVIDER_TOOLS["tavily"])]
        )
        self.config["tools"] = "web_search_exa"
        req = await self.mount()
        self.assertIsNone(req.func_tool.get_tool("web_search_exa"))

    async def test_unknown_selected_name_is_kept_but_not_mounted(self):
        await self.start(selected=["removed_tool"])
        req = await self.mount()
        self.assertIn("removed_tool", self.config["tools"])
        self.assertIsNone(req.func_tool.get_tool("removed_tool"))

    async def test_unchanged_selection_is_not_saved_again(self):
        await self.start(selected=["web_search_exa"])
        self.config.save_config_async.reset_mock()
        for _ in range(3):
            await self.mount()
        self.config.save_config_async.assert_not_awaited()

    # Mounting

    async def test_selected_tool_is_added_next_to_the_default_engine(self):
        await self.start(selected=["web_search_exa"])
        pool = self.native(*PROVIDER_TOOLS["tavily"])
        defaults = list(pool.tools)
        other = FakeTool("another_plugin_tool")
        pool.add_tool(other)
        req = FakeRequest(pool)
        untouched = req.prompt, req.system_prompt, req.contexts, req.conversation
        await self.plugin.mount_search_tools(event(), req)

        self.assertIs(req.func_tool, pool)
        self.assertEqual(
            req.func_tool.names(),
            [*PROVIDER_TOOLS["tavily"], "another_plugin_tool", "web_search_exa"],
        )
        for tool in (*defaults, other):
            self.assertIs(req.func_tool.get_tool(tool.name), tool)
        self.assertIsInstance(
            req.func_tool.get_tool("web_search_exa"), self.classes["web_search_exa"]
        )
        self.assertEqual(
            (req.prompt, req.system_prompt, req.contexts, req.conversation), untouched
        )

    async def test_marked_tool_is_added_when_the_request_lacks_it(self):
        await self.start(selected=["web_search_exa"])
        self.session_config = profile("exa")
        req = await self.mount(self.native(*PROVIDER_TOOLS["exa"]))
        self.assertEqual(
            set(req.func_tool.names()),
            {*PROVIDER_TOOLS["exa"], *PROVIDER_TOOLS["tavily"]},
        )

    async def test_each_request_gets_its_own_tool_instance(self):
        await self.start(selected=["web_search_exa"])
        first = (await self.mount()).func_tool.get_tool("web_search_exa")
        second = (await self.mount()).func_tool.get_tool("web_search_exa")
        self.assertIsNot(first, second)

    async def test_nothing_is_mounted_without_native_search(self):
        await self.start(selected=["web_search_exa"])
        for config in (profile(enabled=False), profile(runtime="dify"), {}, None):
            with self.subTest(config=config):
                self.session_config = config
                self.assertIsNone((await self.mount()).func_tool)

    async def test_nothing_selected_leaves_the_request_alone(self):
        await self.start(configs={"default": profile(enabled=False)})
        self.session_config = profile()
        self.assertIsNone((await self.mount()).func_tool)

    # Failure handling

    async def test_missing_runtime_keeps_the_selection_and_logs_once(self):
        await self.start(
            layout="missing", selected=["web_search_exa"], locked=["web_search_tavily"]
        )
        for _ in range(3):
            self.assertIsNone((await self.mount()).func_tool)
        self.assertEqual(self.config["tools"], ["web_search_exa"])
        self.assertEqual(self.config["_framework_tools"], ["web_search_tavily"])
        self.config.save_config_async.assert_not_awaited()
        self.logger.error.assert_called_once()

    async def test_failing_default_lookup_still_mounts_and_keeps_marks(self):
        self.load(selected=["web_search_exa", "web_search_tavily"])
        self.config["_framework_tools"] = ["web_search_tavily"]
        self.modules[RUNTIME_SEARCH].apply_web_search.side_effect = TypeError(
            "signature changed"
        )
        await self.plugin.initialize()
        for _ in range(2):
            req = await self.mount()
            self.assertIsNotNone(req.func_tool.get_tool("web_search_exa"))
        self.assertEqual(self.config["_framework_tools"], ["web_search_tavily"])
        self.assertEqual(self.config["tools"], ["web_search_exa", "web_search_tavily"])
        self.logger.error.assert_called_once()

    async def test_save_failure_does_not_stop_mounting(self):
        self.load(selected=["web_search_exa"])
        self.config.save_config_async.side_effect = OSError("read-only")
        await self.plugin.initialize()
        req = await self.mount()
        self.assertIsNotNone(req.func_tool.get_tool("web_search_exa"))
        self.logger.warning.assert_called()

    async def test_session_config_failure_does_not_break_the_request(self):
        await self.start(selected=["web_search_exa"])
        self.context.get_config.side_effect = RuntimeError("unavailable")
        self.assertIsNone((await self.mount()).func_tool)
        self.logger.warning.assert_called()


if __name__ == "__main__":
    unittest.main()
