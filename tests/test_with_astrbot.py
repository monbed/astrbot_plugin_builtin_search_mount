"""Checks of the plugin against the real AstrBot modules it relies on.

Skipped unless AstrBot is installed, for example with
``pip install AstrBot==4.30.0``. No network access or API key is needed.
"""

import copy
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def find(node, key):
    """Return the first value stored under ``key`` anywhere in nested dicts."""
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for value in node.values():
            found = find(value, key)
            if found is not None:
                return found
    return None


@unittest.skipUnless(importlib.util.find_spec("astrbot"), "AstrBot is not installed")
class RealFrameworkTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        # AstrBot creates its data directory on import; keep it out of the repo.
        cls.root = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(cls.root.cleanup)
        os.environ["ASTRBOT_ROOT"] = cls.root.name

        from astrbot.core.astr_agent_runtime.main_agent import web_search
        from astrbot.core.astr_agent_runtime.tools import web_search_tools
        from astrbot.core.config import default

        cls.registration = web_search
        cls.native = web_search_tools
        cls.default_config = default.DEFAULT_CONFIG
        cls.providers = find(
            default.CONFIG_METADATA_3, "provider_settings.websearch_provider"
        )["options"]
        spec = importlib.util.spec_from_file_location("search_mount", ROOT / "main.py")
        cls.plugin_module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.plugin_module)

    async def start(self, provider="tavily", *, tools=(), framework_tools=()):
        """Build the plugin with a real profile and a real plugin configuration."""
        from astrbot.api import AstrBotConfig

        self.profile = copy.deepcopy(self.default_config)
        self.profile["provider_settings"].update(
            web_search=True, websearch_provider=provider
        )
        folder = tempfile.mkdtemp(dir=self.root.name)
        path = Path(folder, "plugin_config.json")
        path.write_text(
            json.dumps(
                {"tools": list(tools), "_framework_tools": list(framework_tools)}
            ),
            encoding="utf-8",
        )
        schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
        self.config = AstrBotConfig(config_path=str(path), schema=schema)
        self.context = SimpleNamespace(
            astrbot_config_mgr=SimpleNamespace(confs={"default": self.profile}),
            get_config=lambda umo=None: self.profile,
        )
        self.plugin = self.plugin_module.Main(self.context, self.config)
        await self.plugin.initialize()

    def event(self, platform="aiocqhttp"):
        return SimpleNamespace(
            unified_msg_origin="bot:GroupMessage:1", get_platform_name=lambda: platform
        )

    def framework_request(self, platform="aiocqhttp"):
        """Build a request the way the framework does before plugin hooks run."""
        from astrbot.api.provider import ProviderRequest

        req = ProviderRequest(prompt="question", system_prompt="Be kind.")
        req.system_prompt += self.registration.apply_web_search(
            req, self.profile["provider_settings"], self.event(platform)
        )
        return req

    def marked(self):
        field = self.config.schema["tools"]
        return {
            name
            for name, subtitle in zip(field["options"], field["subtitles"], strict=True)
            if subtitle.startswith("框架已挂载")
        }

    async def test_every_native_search_tool_is_offered(self):
        await self.start()
        field = self.config.schema["tools"]
        self.assertEqual(field["options"], sorted(self.native.WEB_SEARCH_TOOL_NAMES))
        self.assertTrue(
            all(isinstance(text, str) and text for text in field["subtitles"])
        )

    async def test_marks_match_what_the_framework_mounts_for_each_provider(self):
        self.assertGreater(len(self.providers), 1)
        for provider in self.providers:
            with self.subTest(provider=provider):
                await self.start(provider)
                mounted = set(self.framework_request().func_tool.names())
                self.assertTrue(mounted)
                self.assertEqual(self.marked(), mounted)

    async def test_a_selected_tool_joins_the_default_engine_in_the_request(self):
        await self.start(tools=["web_search_exa", "web_search_tavily"])
        req = self.framework_request()
        defaults = list(req.func_tool.tools)
        await self.plugin.mount_search_tools(self.event(), req)

        kept = req.func_tool.tools[: len(defaults)]
        for tool, original in zip(kept, defaults, strict=True):
            self.assertIs(tool, original)
        added = req.func_tool.tools[len(defaults) :]
        self.assertEqual([type(tool) for tool in added], [self.native.ExaWebSearchTool])
        sent = {item["function"]["name"] for item in req.func_tool.openai_schema()}
        self.assertEqual(
            sent, {"web_search_tavily", "tavily_extract_web_page", "web_search_exa"}
        )
        self.assertEqual(req.system_prompt, "Be kind.")

    async def test_each_request_owns_its_copy_of_a_mounted_tool(self):
        await self.start(tools=["web_search_exa"])
        first, second = self.framework_request(), self.framework_request()
        await self.plugin.mount_search_tools(self.event(), first)
        await self.plugin.mount_search_tools(self.event(), second)
        one = first.func_tool.get_tool("web_search_exa")
        other = second.func_tool.get_tool("web_search_exa")
        self.assertIsNot(one, other)
        self.assertIsNot(one.parameters, other.parameters)
        self.assertEqual(one, self.native.ExaWebSearchTool())

    async def test_a_mounted_tool_reads_its_key_from_the_session_profile(self):
        await self.start(tools=["web_search_exa"])
        req = self.framework_request()
        await self.plugin.mount_search_tools(self.event(), req)
        run_context = SimpleNamespace(
            context=SimpleNamespace(context=self.context, event=self.event())
        )
        result = await req.func_tool.get_tool("web_search_exa").call(
            run_context, query="astrbot"
        )
        # No key is saved in this profile, so the tool stops before any request.
        self.assertEqual(result, "Error: Exa API key is not configured in AstrBot.")

    async def test_webchat_gets_the_frameworks_citation_instructions(self):
        prompt = self.registration.WEB_SEARCH_CITATION_PROMPT
        await self.start("firecrawl", tools=["web_search_exa"])
        req = self.framework_request("webchat")
        self.assertNotIn(prompt, req.system_prompt)
        tools = len(req.func_tool.tools)
        await self.plugin.mount_search_tools(self.event("webchat"), req)
        self.assertEqual(req.system_prompt.count(prompt), 1)
        self.assertEqual(len(req.func_tool.tools), tools + 1)

        await self.start("tavily", tools=["web_search_exa"])
        req = self.framework_request("webchat")
        await self.plugin.mount_search_tools(self.event("webchat"), req)
        self.assertEqual(req.system_prompt.count(prompt), 1)

    async def test_the_selection_of_an_old_version_is_migrated_and_saved(self):
        await self.start(
            tools=["web_search_exa", "web_search_tavily"],
            framework_tools=["web_search_tavily"],
        )
        saved = json.loads(
            Path(self.config.config_path).read_text(encoding="utf-8-sig")
        )
        self.assertEqual(saved, {"tools": ["web_search_exa"], "_framework_tools": []})

    def test_the_request_hook_is_registered(self):
        from astrbot.core.star.star_handler import EventType, star_handlers_registry

        handlers = star_handlers_registry.get_handlers_by_module_name("search_mount")
        self.assertEqual(
            [(handler.handler_name, handler.event_type) for handler in handlers],
            [("mount_search_tools", EventType.OnLLMRequestEvent)],
        )


if __name__ == "__main__":
    unittest.main()
