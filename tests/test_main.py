"""Tests of the plugin's own logic against stand-ins for the framework.

They run without AstrBot installed. ``test_with_astrbot.py`` checks the same
plugin against the real framework modules.
"""

import importlib.util
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

TOOLS_MODULE = "astrbot.core.astr_agent_runtime.tools.web_search_tools"
MOUNT_MODULE = "astrbot.core.astr_agent_runtime.main_agent.web_search"
PLUGIN_PATH = Path(__file__).resolve().parents[1] / "main.py"

DEFAULT_TOOLS = {
    "tavily": ("web_search_tavily", "tavily_extract_web_page"),
    "exa": ("web_search_exa",),
    "firecrawl": ("web_search_firecrawl",),
}
ALL_TOOLS = sorted(name for names in DEFAULT_TOOLS.values() for name in names)
CITED_TOOLS = {"web_search_tavily", "web_search_exa"}
CITATION = "\nCite search results.\n"


class FakeTool:
    name = ""
    description = "A search tool"

    def __init__(self, name=None):
        if name is not None:
            self.name = name


class FakeToolSet:
    def __init__(self, tools=None):
        self.tools = list(tools or [])

    def add_tool(self, tool):
        self.tools = [item for item in self.tools if item.name != tool.name]
        self.tools.append(tool)

    def get_tool(self, name):
        return next((tool for tool in self.tools if tool.name == name), None)

    def names(self):
        return [tool.name for tool in self.tools]

    def __iter__(self):
        return iter(self.tools)

    def __bool__(self):
        return bool(self.tools)


class FakeRequest:
    def __init__(self, func_tool=None, system_prompt=""):
        self.func_tool = func_tool
        self.system_prompt = system_prompt
        self.prompt = "question"
        self.contexts = [{"role": "user", "content": "earlier"}]


class FakeStar:
    def __init__(self, context):
        self.context = context


class FakeConfig(dict):
    def __init__(self, tools=(), framework_tools=()):
        super().__init__(tools=list(tools), _framework_tools=list(framework_tools))
        self.schema = {"tools": {"options": [], "subtitles": []}}
        self.save_config_async = AsyncMock(return_value=True)


def profile(provider="tavily", *, search=True, runtime="astrbot"):
    return {
        "agent": {"runtime": runtime},
        "provider_settings": {"web_search": search, "websearch_provider": provider},
    }


def event(platform="aiocqhttp"):
    return SimpleNamespace(
        unified_msg_origin="bot:GroupMessage:1", get_platform_name=lambda: platform
    )


def module(name, **members):
    result = ModuleType(name)
    result.__dict__.update(members)
    return result


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def load(self, *, profiles=None, tools=(), framework_tools=(), framework=True):
        """Import the plugin against stand-in framework modules and build it."""
        self.logger = Mock()
        self.classes = {
            name: type(name, (FakeTool,), {"name": name, "__module__": TOOLS_MODULE})
            for name in ALL_TOOLS
        }

        def citation_instructions(source, req):
            cited = CITED_TOOLS.intersection(req.func_tool.names())
            wanted = source.get_platform_name() == "webchat" and cited
            return CITATION if wanted and CITATION not in req.system_prompt else ""

        def apply_web_search(req, settings, source):
            if req.func_tool is None:
                req.func_tool = FakeToolSet()
            for name in DEFAULT_TOOLS[settings["websearch_provider"]]:
                req.func_tool.add_tool(self.classes[name]())
            return citation_instructions(source, req)

        self.apply_web_search = Mock(side_effect=apply_web_search)
        self.citation_instructions = Mock(side_effect=citation_instructions)
        modules = {
            "astrbot": module("astrbot", __path__=[]),
            "astrbot.api": module(
                "astrbot.api",
                AstrBotConfig=FakeConfig,
                FunctionTool=FakeTool,
                ToolSet=FakeToolSet,
                logger=self.logger,
            ),
            "astrbot.api.event": module(
                "astrbot.api.event",
                AstrMessageEvent=SimpleNamespace,
                filter=SimpleNamespace(on_llm_request=lambda: lambda func: func),
            ),
            "astrbot.api.provider": module(
                "astrbot.api.provider", ProviderRequest=FakeRequest
            ),
            "astrbot.api.star": module(
                "astrbot.api.star", Context=SimpleNamespace, Star=FakeStar
            ),
            # None makes the import fail, as it would after a framework change.
            TOOLS_MODULE: None,
            MOUNT_MODULE: module(
                MOUNT_MODULE,
                apply_web_search=self.apply_web_search,
                _get_citation_instructions=self.citation_instructions,
            ),
        }
        if framework:
            modules[TOOLS_MODULE] = module(
                TOOLS_MODULE,
                # Neither of these two is a search tool defined by the module.
                FunctionTool=FakeTool,
                Imported=type("Imported", (FakeTool,), {"name": "imported"}),
                **self.classes,
            )
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)

        spec = importlib.util.spec_from_file_location("plugin_under_test", PLUGIN_PATH)
        plugin_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(plugin_module)
        self.profiles = profiles or {"default": profile()}
        self.session_profile = next(iter(self.profiles.values()))
        self.config = FakeConfig(tools, framework_tools)
        self.context = SimpleNamespace(
            astrbot_config_mgr=SimpleNamespace(confs=self.profiles),
            get_config=lambda umo=None: self.session_profile,
        )
        self.plugin = plugin_module.Main(self.context, self.config)

    async def start(self, **kwargs):
        self.load(**kwargs)
        await self.plugin.initialize()

    async def request(self, *existing, platform="aiocqhttp", system_prompt=""):
        """Run the hook on a request that already has the named tools."""
        pool = FakeToolSet(FakeTool(name) for name in existing) if existing else None
        req = FakeRequest(pool, system_prompt)
        await self.plugin.mount_search_tools(event(platform), req)
        return req

    def marked(self):
        field = self.config.schema["tools"]
        return {
            name
            for name, subtitle in zip(field["options"], field["subtitles"], strict=True)
            if subtitle.startswith("框架已挂载")
        }

    # The settings page

    async def test_settings_page_lists_the_tools_and_marks_the_default_engine(self):
        await self.start()
        self.assertEqual(self.config.schema["tools"]["options"], ALL_TOOLS)
        self.assertEqual(self.marked(), set(DEFAULT_TOOLS["tavily"]))
        self.assertIn("A search tool", self.config.schema["tools"]["subtitles"][0])

    async def test_a_tool_is_marked_only_if_every_search_profile_mounts_it(self):
        await self.start(
            profiles={
                "a": profile("tavily"),
                "b": profile("tavily"),
                "off": profile("exa", search=False),
                "dify": profile("exa", runtime="dify"),
            }
        )
        self.assertEqual(self.marked(), set(DEFAULT_TOOLS["tavily"]))
        self.profiles["b"]["provider_settings"]["websearch_provider"] = "exa"
        await self.request()
        self.assertEqual(self.marked(), set())

    async def test_marks_follow_the_default_engine_without_asking_every_request(self):
        await self.start()
        asked = self.apply_web_search.call_count
        await self.request()
        await self.request()
        self.assertEqual(self.apply_web_search.call_count, asked)

        self.profiles["default"]["provider_settings"]["websearch_provider"] = "exa"
        await self.request()
        self.assertEqual(self.marked(), set(DEFAULT_TOOLS["exa"]))

    async def test_nothing_is_marked_when_no_profile_uses_native_search(self):
        await self.start(profiles={"default": profile(search=False)})
        self.assertEqual(self.config.schema["tools"]["options"], ALL_TOOLS)
        self.assertEqual(self.marked(), set())

    # Upgrading from 1.1.0 or earlier

    async def test_tools_checked_automatically_by_old_versions_are_unchecked_once(self):
        await self.start(
            tools=["web_search_exa", "web_search_tavily", "tavily_extract_web_page"],
            framework_tools=["web_search_tavily", "tavily_extract_web_page"],
        )
        self.assertEqual(self.config["tools"], ["web_search_exa"])
        self.assertEqual(self.config["_framework_tools"], [])
        self.config.save_config_async.assert_awaited_once()

    async def test_the_selection_is_never_rewritten_afterwards(self):
        await self.start(tools=["web_search_tavily", "web_search_exa"])
        await self.request(*DEFAULT_TOOLS["tavily"])
        self.assertEqual(self.config["tools"], ["web_search_tavily", "web_search_exa"])
        self.config.save_config_async.assert_not_awaited()

    # Mounting

    async def test_a_selected_tool_is_mounted_beside_what_the_request_has(self):
        await self.start(tools=["web_search_exa"])
        req = FakeRequest(FakeToolSet(FakeTool(name) for name in ("a", "b")))
        pool, before = req.func_tool, list(req.func_tool.tools)
        await self.plugin.mount_search_tools(event(), req)

        self.assertIs(req.func_tool, pool)
        self.assertEqual(req.func_tool.tools[:2], before)
        self.assertIsInstance(req.func_tool.tools[2], self.classes["web_search_exa"])
        self.assertEqual((req.prompt, req.system_prompt), ("question", ""))

    async def test_a_tool_the_request_already_has_is_left_alone(self):
        await self.start(tools=["web_search_tavily", "web_search_exa"])
        req = FakeRequest(FakeToolSet([FakeTool("web_search_tavily")]))
        original = req.func_tool.tools[0]
        await self.plugin.mount_search_tools(event(), req)
        self.assertIs(req.func_tool.get_tool("web_search_tavily"), original)
        self.assertEqual(req.func_tool.names(), ["web_search_tavily", "web_search_exa"])

    async def test_a_request_without_tools_gets_a_tool_pool(self):
        await self.start(tools=["web_search_exa"])
        self.assertEqual((await self.request()).func_tool.names(), ["web_search_exa"])

    async def test_each_request_gets_its_own_instance(self):
        await self.start(tools=["web_search_exa"])
        first = (await self.request()).func_tool.tools[0]
        second = (await self.request()).func_tool.tools[0]
        self.assertIsNot(first, second)

    async def test_nothing_is_mounted_unless_the_session_uses_native_search(self):
        await self.start(tools=["web_search_exa"])
        for session_profile in (profile(search=False), profile(runtime="dify"), {}):
            with self.subTest(profile=session_profile):
                self.session_profile = session_profile
                self.assertIsNone((await self.request()).func_tool)

    async def test_a_missing_runtime_setting_means_the_native_agent(self):
        await self.start(tools=["web_search_exa"])
        self.session_profile = {"provider_settings": {"web_search": True}}
        self.assertEqual((await self.request()).func_tool.names(), ["web_search_exa"])

    async def test_names_the_framework_does_not_have_are_ignored(self):
        await self.start(tools=["gone", None, {"a": 1}, "web_search_exa"])
        self.assertEqual((await self.request()).func_tool.names(), ["web_search_exa"])
        self.config["tools"] = []
        self.assertIsNone((await self.request()).func_tool)

    # WebChat citations

    async def test_webchat_is_told_to_cite_a_mounted_tool(self):
        await self.start(
            profiles={"default": profile("firecrawl")}, tools=["web_search_exa"]
        )
        req = await self.request(
            "web_search_firecrawl", platform="webchat", system_prompt="Be kind."
        )
        self.assertEqual(req.system_prompt, "Be kind." + CITATION)

    async def test_citation_instructions_are_not_added_twice_or_elsewhere(self):
        await self.start(tools=["web_search_exa"])
        req = await self.request(
            platform="webchat", system_prompt="Be kind." + CITATION
        )
        self.assertEqual(req.system_prompt, "Be kind." + CITATION)
        req = await self.request(platform="aiocqhttp", system_prompt="Be kind.")
        self.assertEqual(req.system_prompt, "Be kind.")

    async def test_the_framework_is_not_asked_when_nothing_was_mounted(self):
        await self.start(tools=["web_search_tavily"])
        await self.request("web_search_tavily", platform="webchat")
        self.citation_instructions.assert_not_called()

    # Framework changes

    async def test_without_the_tools_module_the_plugin_loads_and_stays_idle(self):
        await self.start(tools=["web_search_exa"], framework=False)
        self.logger.error.assert_called_once()
        for _ in range(3):
            self.assertIsNone((await self.request()).func_tool)
        self.logger.error.assert_called_once()
        self.assertEqual(self.config["tools"], ["web_search_exa"])
        self.assertEqual(self.config.schema["tools"]["options"], [])

    async def test_a_failing_registration_costs_only_marks_and_citations(self):
        self.load(tools=["web_search_exa"])
        self.apply_web_search.side_effect = TypeError("signature changed")
        await self.plugin.initialize()
        self.assertEqual(self.config.schema["tools"]["options"], ALL_TOOLS)
        self.assertEqual(self.marked(), set())
        for _ in range(3):
            req = await self.request(platform="webchat")
            self.assertEqual(req.func_tool.names(), ["web_search_exa"])
        self.logger.warning.assert_called_once()
        self.assertEqual(self.apply_web_search.call_count, 1)
        self.citation_instructions.assert_not_called()

    async def test_unreadable_profiles_cost_only_marks_and_citations(self):
        self.load(tools=["web_search_exa"])
        del self.context.astrbot_config_mgr
        await self.plugin.initialize()
        self.assertEqual(self.config.schema["tools"]["options"], ALL_TOOLS)
        self.assertEqual(self.marked(), set())
        for _ in range(3):
            self.assertEqual(
                (await self.request()).func_tool.names(), ["web_search_exa"]
            )
        self.logger.warning.assert_called_once()

    async def test_failing_citation_instructions_do_not_stop_mounting(self):
        await self.start(tools=["web_search_exa"])
        self.citation_instructions.side_effect = AttributeError("renamed")
        for _ in range(3):
            req = await self.request(platform="webchat", system_prompt="Be kind.")
            self.assertEqual(req.func_tool.names(), ["web_search_exa"])
            self.assertEqual(req.system_prompt, "Be kind.")
        self.logger.warning.assert_called_once()
        self.assertEqual(self.citation_instructions.call_count, 1)

    async def test_a_failed_migration_save_does_not_stop_the_plugin(self):
        self.load(
            tools=["web_search_exa", "web_search_tavily"],
            framework_tools=["web_search_tavily"],
        )
        self.config.save_config_async.side_effect = OSError("read-only")
        await self.plugin.initialize()
        self.assertEqual(self.config["tools"], ["web_search_exa"])
        self.assertEqual((await self.request()).func_tool.names(), ["web_search_exa"])


if __name__ == "__main__":
    unittest.main()
