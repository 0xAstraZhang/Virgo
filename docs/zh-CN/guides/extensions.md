# Virgo 扩展

[文档中心](../README.md) · [项目首页](../../../README.zh-CN.md) · [English](../../en/guides/extensions.md)

Virgo 在会话启动时通过 `setup(api)` 加载可选的 Python 扩展。7 个内置扩展是 `skills`、`ask_user`、`subagent`、`background`、`web`、`mcp` 和 `todo`。

## 子代理

主对话使用 `agent(description, prompt)` 委派工作。在 `prompt` 中写明任务、适用的用户约束和预期结果。子代理也会收到发起分支上用户消息的有限摘录，其中可包含压缩前的消息。

要为新建子代理选择模型，请在用户设置 `~/.virgo/settings.json` 中填写 `subagents.model`，可填写模型 ID，也可显式指定服务商，例如 `{"subagents": {"model": "anthropic/claude-haiku-4-5"}}`。默认值为 `null`，表示采用创建时的父代理模型。使用原 `agent_id` 续派或恢复会话时，子代理继续使用创建时锁定的模型。项目配置及启动覆盖项均不能指定子代理模型。

`subagents.effort` 可指定子代理模型支持的推理强度。默认值为 `null`，表示优先沿用父级推理强度，档位不兼容时使用子模型默认设置。委派时，显式指定的档位不受支持、模型不可用或缺少凭据都会返回错误。

只有主代理可以创建或续用子代理。前台调用等待子代理完成，返回回答和可复用的 `agent_id`。传入同一 ID 和新的提示即可续用空闲子代理。`/subagents` 列出会话中的子对话，恢复会话后也能查看已保存的子代理。使用 `--no-session` 时，只能在当前会话打开期间复用。启用压缩时，子代理可以调用 `compact_context`。

| 操作 | 工具与结果 |
| --- | --- |
| 在后台启动 | 给 `agent` 或选定的 `bash`、`powershell` 工具传入 `background=true`。启动子代理返回 `agent_id` 和 `job_id`，启动 Shell 返回 `job_id` 及实时日志的 `output_id`。 |
| 列出后台任务 | `job_list()` 列出属于当前主对话的 Shell 和子代理任务。任务管理器保留运行中的任务和最近完成的 256 个任务。 |
| 查看或等待 | `job_output(id=…)` 返回快照。传单个 ID 可查看输出预览或子代理进度，传 ID 列表返回 `completed` 和 `pending` 两组。`wait` 接受 0–600 秒，正数表示等待任一所选任务完成。用户输入可提前结束等待。 |
| 停止运行 | `job_kill(id=…)` 请求取消任务。对于子代理，返回的 `agent_id` 可用于在本次运行释放子对话后续用它。 |

`read_only=true` 将子代理限定为只读、非进程类工具，续用子代理或恢复会话时继续生效。它可按权限读取文件、已保存输出，使用只读 MCP 工具和网页工具。可用工具中排除 Shell、`write`、`edit`、会修改状态的外部工具和 `request_permissions`。在沙箱中，父代理生效的读写授权对子代理均只提供读取权限。

重新打开会话时，已记录开始但缺少结束状态的运行显示为 `incomplete`（未确认完成）。查看轨迹不会改写文件。续派该子代理时，会在追加新记录前修复末尾未写完的记录。

子代理失败或被取消时，父代理收到停止原因和可用的近期工具结果。成功的 `write` 和 `edit` 结果可包含受影响的路径。

## 技能

在交互会话中输入 `/skills` 选择当前可用的技能，也可以输入 `/skills 检查总数`，将任务与所选技能一起提交。确认时会再次核对该技能是否仍然可用。取消会返回输入框。打印模式下，`/skills` 列出可用技能的名称和说明。

可以用 `/skill:<名称> [任务]` 直接加载技能。命令按最长的完整技能名匹配。例如，`Data` 与 `Data Tools` 同时存在时，`/skill:Data Tools 检查总数` 会加载 `Data Tools`。`.agents/skills` 或 `.virgo/skills` 下的项目技能优先于同名用户技能。项目技能列出位置后，模型即可读取其 `SKILL.md`。

在 **Workspace-Edit** 和 **Read-Only** 下，`VIRGO_HOME`（默认为 `~/.virgo`）中的私有用户技能会列出供用户运行的命令。运行命令即可加载技能说明。说明中的相对路径仍以私有技能目录为基准，如需使用配套文件，请将其提供到工作区。在 **No-Limit** 下，模型会收到用户技能的位置，可用普通文件工具读取。

## 向用户提问

在交互式会话中，主代理可以调用 `ask_user(question, options)` 并等待你回答。没有选项时直接输入答案。提供选项时最多三项，第一项标为推荐，也可自行输入答案。关闭提问或取消时不记录答案。仅由通知唤醒的运行使用 `askUser.unattendedTimeout` 设置超时，默认为 300 秒。

## 选择加载哪些扩展

在 `~/.virgo/settings.json` 中设置 `extensions.<id>.enabled`。随包扩展与自定义文件使用同一个开关。自定义文件的 ID 是去掉最后一个 `.py` 的文件名。扩展默认启用。以下配置启用技能，关闭网页工具和任务清单。

```json
{
  "extensions": {
    "skills": { "enabled": true },
    "web": { "enabled": false },
    "todo": { "enabled": false }
  }
}
```

配置在下次会话启动时生效。加载器在导入前跳过已禁用的实现。命令行参数 `--no-extensions` 会为本次会话关闭所有可选扩展，包括显式启用的扩展。核心文件工具、Shell 和权限检查仍然可用。

## 来源与项目信任

用户扩展位于 `~/.virgo/extensions/*.py`，项目扩展位于 `.virgo/extensions/*.py`。项目扩展文件和项目级 `extensions` 设置都需要显式信任，可以在用户配置中指定 `extensions.trustedProjects`，或传入 `--trust-project-extensions`。项目 MCP 配置、提供商、Shell 和网页路由也遵循这一信任边界。参见[执行边界与沙箱](sandbox.md)。

`skills`、`ask_user`、`subagent`、`background` 和 `web` 是五个保留的内置 ID。对于 `mcp`、`todo` 和自定义 ID，优先级从高到低为受信任项目文件、用户文件和内置实现。`trustedProjects` 为配置保留。

## 处理用户输入

`input` 处理函数可以返回 `Handled(message)` 直接答复用户，操作完成且没有输出时可返回 `Handled()`。打印模式会将这条答复作为命令结果输出。返回 `Handled(message, is_error=True)` 可以拒绝输入，打印模式会将原因写入标准错误，并以状态码 1 退出。

## 声明扩展工具

在 `AgentTool` 上使用 `side_effect="read"` 声明只读工具，使用 `side_effect="write"` 声明可修改状态的工具。直接填写面向模型的说明和参数模式。`spec()` 返回工具声明，界面控件可通过 `api.t(...)` 本地化。

逐项说明工具参数，包括嵌套字段、可接受的值以及省略时的行为。将调用结果、影响后续操作的状态、输出 ID 和续读方式放在 `ToolResult.content`，模型才能收到。仅供界面展示的数据可放入 `ToolResult.details`。

扩展工具执行失败时应设置 `ToolResult.is_error`，返回 JSON 时也一样。Anthropic 直接接收该标志。使用 OpenAI 兼容接口时，Virgo 会在发给模型的工具输出末尾附上失败标记。

`ai/validate.py` 对内置工具使用的模式子集执行校验和类型转换，包括必填属性、类型、范围、模式、枚举和 `anyOf`。整数字段的 JSON 数值若为整数，回调收到 Python `int`。扩展的 JSON Schema 关键字透传，由外部工具或 MCP 服务器校验。

路径等字符串参数要求传入字符串。数组参数接受数组或编码为 JSON 数组的字符串。工具若支持单项简写，可在 Schema 中声明该输入形式，或在工具的 `prepare_arguments` 回调中显式转换。服务商传来的工具参数含 JSON 语法错误时，工具不会启动。解析器能定位错误时，回执给出行号和列号，并省略参数原文。

## Todos（`todo`）

`todo_write` 整体替换主对话的清单。最多 64 项，每项包含 `content`（1–2,048 个字符，不能全为空白）和 `status`（`pending`、`in_progress` 或 `completed`）。传入空数组即可清空。

```json
{
  "todos": [
    {"content": "检查接口", "status": "completed"},
    {"content": "更新调用方", "status": "in_progress"}
  ]
}
```

成功时返回 `Todos updated.`，并在当前分支的结果详情中保存完整清单。更新无效时保留上次成功的状态。未完成的清单可在恢复会话时还原，也可跨上下文压缩保留。当前上下文中新提交的清单优先于保留的快照。

## 网页搜索与抓取

`web_search` 接受查询和可选的结果数量 `limit`（1–10，默认 5）。`web_fetch` 接受公开的 HTTP(S) `url`。网页扩展根据服务商和设置选择托管能力或客户端工具。可用 `/search` 和 `/fetch` 查看或更改选择。HTTP 直连会将 HTML 转为 Markdown。当提取的文本超过 32 KiB 时，客户端抓取工具返回预览和 `output_id`，可用 `read_output` 按行读取或搜索已保存的文本。

## MCP（`mcp`）

作为内置扩展默认启用，使用官方
[Model Context Protocol Python SDK](https://github.com/modelcontextprotocol/python-sdk)
（已包含在 Virgo 核心依赖中，仅在配置了至少一个服务器时延迟导入，未配置 MCP 的会话零 SDK 冷启动开销）。

在 `~/.virgo/mcp.json`（或受信任项目的 `.virgo/mcp.json`）中按通用格式配置服务器：

```json
{
  "mcpServers": {
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"}
    },
    "issues": {
      "url": "https://mcp.example.org/mcp",
      "headers": {"Authorization": "Bearer ${ISSUES_TOKEN}"}
    },
    "legacy": {
      "type": "sse",
      "url": "http://127.0.0.1:8000/sse"
    }
  }
}
```

每个服务器选择一种端点。

| 端点 | 配置 |
| --- | --- |
| stdio | 通过 `command` 和 `SandboxExecutor` 在 Host 上启动进程。`command`、可选的 `args` 和 `env` 均支持 `${VARIABLE}` 展开。原生 Windows 支持 PATH 查找与 `.cmd` / `.bat` 包装命令，例如 `npx`。 |
| Streamable HTTP | 通过 `url` 从 Host 连接到绝对 HTTP 或 HTTPS 地址。可省略传输类型，也可指定 `http` 或 `streamable-http`。 |
| 旧版 HTTP+SSE | 将传输类型设为 `sse`，并将 `url` 设为服务端的 SSE 端点。 |

用 `type` 或 `transport` 指定传输类型。两者同时出现时，必须指向同一种传输。
URL 端点可通过 `headers` 对象设置字符串请求头。请求头名称不区分大小写，且必须唯一。
Virgo 在连接前展开请求头值中的 `${VARIABLE}`，并报告缺失的环境变量。
MCP 错误消息和诊断记录会隐去完整的请求头值。对于 `Authorization` 和 `Proxy-Authorization`，
如果认证方案名后的凭据至少有三个字符，单独出现的凭据也会被隐去。
支持回环地址，包括用方括号包围的 IPv6 地址。URL 中不能含有片段或控制字符。
请直接填写最终端点地址。工具调用遇到重定向会失败，Virgo 不会自动重新提交调用。

配置优先级从低到高依次为用户 `mcp.json`、用户 `settings.json`、受信任项目的
`.virgo/mcp.json` 与 `.virgo/settings.json`。设置文件使用同一 `mcpServers` 键。
项目级条目需通过 `extensions.trustedProjects` 或 `--trust-project-extensions` 显式信任。
禁用的条目会被跳过。启动等待有时间上限，主会话与子 Agent 共享每个服务器的连接。
`callTimeout` 可调整默认 300 秒的工具调用超时，`includeTools` / `excludeTools` 按 glob 模式过滤工具。单次调用超时会取消该请求并报告远端结果未知，连接正常时仍可发起其他调用。

工具名为 `mcp__<server>__<tool>`。超长或冲突名称会追加确定性哈希后缀。
只读工具直接执行。可能修改状态的工具在 **Read-Only** 与 **Workspace-Edit** 下需要审批，在 **No-Limit** 下直接执行。
**始终允许**授权绑定到 SHA-256 指纹。stdio 指纹由展开后的命令、参数与环境变量覆盖项计算。
URL 指纹由规范化的传输类型、完整配置地址（含查询字符串），以及按小写名称排序的已展开请求头计算。
这些输入发生变化时，需要重新授权。

扩展与 MCP 每次返回的文本共用 50 KiB 和 2,000 行的预览预算。超限的文本块可合并保存，也可分别附带输出 ID。MCP 错误文本在保存前脱敏。在发起会话中用 `read_output(output_id=…, offset=1, limit=200)` 查看开头的行，按提示的下一行偏移续读，用 `pattern` 搜索，或用 `tail=true` 查看末尾。

`/mcp` 列出已配置的服务器和工具数量，`/mcp reconnect` 重新加载配置。配置服务器后，`mcp_status` 可查看缓存的连接状态和因模式无效而跳过的工具。

MCP 工具和资源读取可内联返回 PNG、JPEG、GIF、WebP 图像，每张解码后最多 5 MiB。资源条目的 `image_index` 是图像在返回列表中从 0 开始的索引。更大的图像及其他二进制资源附带 `encoding="base64"` 和用于读取编码数据的 `output_id`。附件存储失败时会标出失败项并保留其他可用内容。stdio 连接断开时，错误及其诊断记录可包含脱敏的 stderr 尾部。

在同一条模型回复中，同一配置服务的两个工具都声明 `readOnlyHint: true` 时可以并发。资源读取和列表查询也按所选服务的只读调用处理。写入工具或未明确声明只读的工具会等待同服务之前的调用，返回后该服务的后续调用才能开始。不同服务的调用可以并发。

声明 MCP resources 能力的服务器提供 `list_mcp_resources`、`list_mcp_resource_templates` 和 `read_mcp_resource`。每次调用都指定服务器，将返回的 nextCursor 作为 cursor 获取下一页，并在同一服务器读取 URI。支持仅提供资源的服务器。

序列化的资源结果超出文本预算时，预览会给出已保存的资源 JSON 的 ID。用预览中的 ID 按行分页或按模式搜索。资源条目内部的 ID 指向该附件。

有可用 MCP 工具时，设置 `extensions.mcp.deferTools` 为 `true` 可启用 `tool_search`。按服务器、名称或说明搜索，每次最多向后续请求添加五个匹配项。每个运行时独立保留最近选中的 20 个工具。重连时会根据目录刷新所选工具。默认直接公开已配置的工具。

[权限与审批](permissions.md) · [架构概览](../development/architecture.md) · [项目信任](../decisions/004-untrusted-project-config-isolation.md)
