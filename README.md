# 内置搜索多工具挂载 (astrbot_plugin_builtin_search_mount)

让 AstrBot 在同一次 LLM 请求中同时挂载多个**框架内置**搜索工具，突破“网页搜索提供商”只能单选的限制。

## 功能特性

- **多引擎同时挂载**：在默认搜索引擎之外，按需补挂载 Exa、Tavily、DeepSeek、SerpApi 等其他内置搜索 / 正文提取工具。
- **自动发现工具**：选项直接取自框架的内置搜索工具，框架新增的工具无需修改插件即可出现在选项中。
- **复用框架实现**：API Key、Key 轮询、错误处理和返回格式全部使用 AstrBot 原生实现，插件不保存任何 Key。
- **不重复、不改写**：请求中已有的工具保持原样，只补上缺少的；你的勾选只由你自己修改。
- **按会话生效**：遵循当前会话使用的框架配置文件，关闭网页搜索或不使用内置 AI 时不做任何改动。

## 环境要求

| 依赖 | 版本要求 | 说明 |
| --- | --- | --- |
| AstrBot | >= 4.30.0 | 使用 4.30.0 新 Agent 运行时中的内置搜索工具；4.28 / 4.29 请使用插件 1.0.2 |
| 执行方式 | AstrBot 内置 AI | 不支持 Dify、Coze 等第三方 Agent 执行器 |

**平台支持**：全平台（不依赖消息平台）。无额外 Python 依赖。

## 安装

1. 在 AstrBot 插件页面右下角点击加号，选择从链接安装，输入：

   ```text
   https://github.com/monbed/astrbot_plugin_builtin_search_mount
   ```

2. 或将整个插件目录放入 AstrBot 的 `data/plugins/` 下，然后重启 AstrBot。

### 从 1.1.0 及更早版本升级

旧版本会替你勾选框架已挂载的工具。1.2.0 起不再自动勾选，升级后首次加载时会把这些自动勾选的项取消，只保留你手动添加的工具。默认引擎的工具仍由框架挂载，功能不受影响；如果希望切换默认引擎后仍保留原引擎的工具，请手动勾选它们。

## 配置

### 前置条件

1. 会话实际使用的框架配置文件须使用 AstrBot 内置 AI 作为执行方式（配置中的 `agent.runtime` 为 `astrbot`，这是默认值）。
2. 在 `AI → 能力 → 网页搜索` 中开启“启用网页搜索”，提供商保留一个常用引擎。
3. 把需要额外使用的引擎 API Key 也保存到**同一份**配置文件中（可临时切换提供商填写并保存，再切回常用引擎；也可以直接编辑配置 JSON）。

### 插件配置项

| 配置项 | 说明 | 默认值 |
| --- | --- | --- |
| 额外挂载的内置搜索工具 | 多选需要与默认引擎同时提供给模型的内置工具。选项和说明自动从框架读取；说明中标注“框架已挂载”的工具已随默认引擎提供，无需勾选 | `[]` |

## 使用示例

### 同时使用 Tavily 与 Exa

在框架配置的 `provider_settings` 中合并以下字段（保留其他已有字段）：

```json
{
  "web_search": true,
  "websearch_provider": "tavily",
  "websearch_tavily_key": ["你的 Tavily Key"],
  "websearch_exa_key": ["你的 Exa Key"]
}
```

框架已默认挂载 Tavily，插件设置中只需勾选 `web_search_exa`（如需 Exa 正文提取，可另外勾选 `exa_get_contents`）。

之后在对话中明确提出要求即可，例如：

```text
分别使用 Tavily 和 Exa 搜索这个问题，再交叉核对结果。
```

> 挂载只代表模型**可以**使用这些工具，是否调用、调用几次仍由模型决定。

## 工作原理

- 插件在主对话的 `on_llm_request` 钩子中，把已勾选但当前请求还没有的内置搜索工具加入请求的工具集。
- 工具执行时由框架按当前会话读取 API Key 等设置；Key 缺失、无效或额度不足时，直接返回内置工具原有的错误信息。
- 工具池中已存在同名工具时保留原实例，不改写工具名称、Schema、描述或启用状态，也不会删除框架或其他插件已加入的工具。
- 在 WebChat 中，补挂载的搜索工具与默认引擎一样会得到框架的引用标注提示。
- “框架已挂载”的标记通过框架自身的搜索注册逻辑得出，插件内没有另一份“引擎 → 工具”对照表。

## 注意事项

- **多份配置文件**：插件的选择对所有配置文件生效，因此只有在所有启用搜索的配置文件中都已挂载的工具才会标注“框架已挂载”。例如配置 A 默认 Tavily、配置 B 默认 Exa，同时勾选两者后，A 只补挂载 Exa，B 只补挂载 Tavily。
- **标注何时更新**：标注在插件加载时计算；之后修改了框架的搜索提供商，会在下一次对话请求时更新。标注只是提示，勾选了已由框架挂载的工具也不会重复挂载。
- **会话配置**：搜索开关、提供商和 Key 取自会话使用的配置文件。4.30.0 的会话字段覆盖不包含这些项，需要让某个会话使用不同引擎时，请把它绑定到另一份配置文件。
- **界面显示**：框架的提供商下拉框仍是单选；补挂载是否生效以实际请求的工具池和调用记录为准。
- 插件不会根据已保存的 Key 自动挂载引擎，也不会自动勾选正文提取工具。
- 内置搜索工具没有公开的插件接口，插件使用了框架内部模块。若日志出现“读取 AstrBot 内置搜索工具失败”，说明当前 AstrBot 版本调整了这些模块：此时插件不再补挂载，框架自带的默认搜索不受影响。

## 目录结构

```text
astrbot_plugin_builtin_search_mount/
├── main.py                   # 插件逻辑
├── _conf_schema.json         # 插件配置定义
├── metadata.yaml             # 插件元信息
├── logo.png
├── tests/
│   ├── test_main.py          # 插件自身逻辑的测试，无需安装 AstrBot
│   └── test_with_astrbot.py  # 对照真实 AstrBot 模块的测试，未安装时自动跳过
├── README.md
├── CHANGELOG.md              # 更新日志
└── LICENSE                   # AGPL-3.0 许可证
```

运行测试（均不联网、不需要 API Key）：

```bash
python -m unittest discover -s tests
```

在安装了 AstrBot 的环境中运行（例如 `pip install AstrBot==4.30.0`），第二组测试会一并执行。

## 相关链接

- [AstrBot 插件开发文档](https://docs.astrbot.app/dev/star/plugin-new.html)
- [AstrBot 网页搜索文档](https://docs.astrbot.app/use/websearch.html)
- [AstrBot 4.30.0 发布说明](https://github.com/AstrBotDevs/AstrBot/blob/v4.30.0/changelogs/v4.30.0.md)

## 更新日志

见 [CHANGELOG.md](CHANGELOG.md)。

## 许可证

本项目基于 [GNU Affero General Public License v3.0](LICENSE) 开源。
