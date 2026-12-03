# Virgo 扩展

[文档中心](../README.md) · [项目首页](../../../README.zh-CN.md) · [English](../../en/guides/extensions.md)

Virgo 在会话启动时通过 `setup(api)` 加载可选 Python 扩展。随包提供的扩展有 `diagnostic_get`、`skills`、`ask_user`、`subagent`、`background`、`web`、`mcp` 和 `todo`。

## 子代理

父代理使用 `agent` 委派任务时，`prompt` 参数提供的模板分为任务（Task）、约束（Constraints）和预期结果（Expected result）三段。父代理应重述适用于子任务的用户约束，包括整个会话都要遵守的限制。没有适用约束时可省略该段。子代理还会收到来源分支用户消息的有界只读摘录，其中可包含上下文压缩前的消息及长消息的首尾。摘录可能遗漏相关指令。父代理的助手回复和工具输出保留在父会话中。

要为新建子代理选择模型，请在用户设置 `~/.virgo/settings.json` 中填写 `subagents.model`，可填写模型 ID，也可显式指定服务商，例如 `{"subagents": {"model": "anthropic/claude-haiku-4-5"}}`。默认值为 `null`，表示采用创建时的父代理模型。使用原 `agent_id` 续派或恢复会话时，子代理继续使用创建时锁定的模型。项目配置及启动覆盖项均不能指定子代理模型。

`subagents.effort` 可指定子代理模型支持的推理强度。默认值为 `null`，表示优先沿用父级推理强度，档位不兼容时使用子模型默认设置。委派时，显式指定的档位不受支持、模型不可用或缺少凭据都会返回错误。

只有主代理可以新建或续用子代理，包括后台委派。子代理可通过 `session_info` 查看自己的上下文用量，启用压缩时可调用 `compact_context`。

每个子代理都有一条独立对话，由 `agent_id` 标识。调用 `agent` 并传入原 ID，可在这条对话中追加任务。重开已保存的会话后，仍可用 `agent_list` 找回子代理。使用 `--no-session` 时，可在当前会话期间多次续用。子代理轮数无限制，旧配置中的 `subagents.maxTurns` 和 `subagents.maxTotalTurns` 均已废弃，可删除。

| 操作 | 工具与回执 |
| --- | --- |
| 委派 | `agent(description, prompt)` 的两个必填字段都要包含非空白文本，默认在前台等待。新建子代理时省略 `agent_id`。设置 `background=true` 可在收到启动回执后处理其他工作。`job_id` 标识这次执行，子代理空闲后可用原 `agent_id` 续派。 |
| 查看任务状态 | `job_output(id=[…], wait=N)` 可等待 Shell 或子代理任务中的任一项完成。回执列出 `completed` 和 `pending`，保留异步完成通知和打印模式下原有的交付要求。传入单个 ID 可读取输出预览，等待被中断时也可查看。 |
| 收取子代理答复 | `agent_wait(job_ids=[…])` 返回子代理答复，并消费等待期间完成的子任务通知。默认 `all` 模式下省略 `timeout` 会将答复列为打印模式交付所需。显式传入 `timeout` 或使用 `mode="any"` 时沿用原有交付要求。 |
| 发送消息 | `agent_send(agent_id, message)` 可向运行中的子代理发送消息。子代理指定 `agent_id="parent"` 可向父代理发送消息。入队回执表示已接受投递，进度消息在主代理的下一轮模型调用中可见。 |
| 提问与答复 | 子代理向 `"parent"` 发送 `kind="question"` 的问题。父代理会收到问题和对应的 `message_id`，前台委派期间也能处理。父代理用 `reply_to=message_id` 答复后，原执行继续。此时默认 `kind="reply"`。发送进度或提出新问题时省略 `reply_to`。父代理向运行中的子代理提问后，答复会在父代理下一次常规模型调用时送达。若问题 ID 已失效，回执会说明无法投递。 |
| 回查历史 | `history_search` 和 `history_read` 可在压缩后检索、读取调用者的原始消息与工具回执。父代理可传入子代理的 `agent_id`，子代理可以查看自己的对话。 |

`agent` 返回 JSON 执行回执。`agent_wait` 的等待时间为 0–600 秒，默认 600 秒。已完成的答案共用 50 KiB 预算，截短的答案可用 `output_id` 和 `next_byte_offset` 续读。L1 压缩后的等待回执占位文本指向第一个被截短的答案。批量等待时，`history_search` 按作业顺序列出这些答案的输出 ID。`job_list` 保留活动任务及监督器最近完成的 256 个任务。`agent_list` 的状态描述可续用的对话，任务状态描述一次执行。

使用 `job_output` 的正数 `wait` 或 `job_input` 的正数 `yield_time` 等待时，同一模型回复中启动或等待的子代理若有待答问题，等待可提前结束。这也包括后台子代理在 `job_input` 开始前已经提出的问题。`wait_ended="needs_reply"` 回执会列出问题，`job_input` 还会报告已经写入的字节数。可用问题的 `message_id` 答复，再次发送输入前先查看任务状态。

调用 `agent` 时可传入 `read_only: true`，在所有权限模式下都将子代理限制为纯只读工具集（移除文件写入、编辑、`file_changes`、Shell 命令、变更类外部/MCP 工具及 `request_permissions`，保留只读文件、Broker、只读 MCP 以及与 Virgo Read-Only 模式一致的网页读取工具）。在沙箱中，父代理已有读取或写入授权的路径，子代理可以直接读取，无需再次确认。`read_only` 模式在创建时锁定，跨复用和会话恢复持续生效。

向 `job_kill` 传入子代理的后台任务 ID 可中断当前运行。回执包含对应的 `agent_id`。待运行结束并释放子代理后，可用 `agent` 续接原有历史。终态回执会说明历史能否续接，或是否已有另一轮运行占用。取消或清理失败时会返回错误。

重新打开会话时，已记录开始但缺少结束状态的运行显示为 `incomplete`（未确认完成）。查看轨迹不会改写文件。续派该子代理时，会在追加新记录前修复末尾未写完的记录。

子代理失败或取消时，父代理会收到近期工具结果。每次 `file_changes` 调用最多列出五项已完成操作及省略项数，移动操作会列出源路径和目标路径。回执同时保留中止原因，并在副作用未知时予以标明。

如果子代理已创建移动目标，但未能移除源文件，已完成列表会省略这次移动。父代理看到的是脱敏后中止原因的末尾（最多 320 个 UTF-8 字节），其中会提示先检查两个路径，核对并处理两处的内容，再继续操作。

## 技能

在交互会话中输入 `/skills` 选择当前可用的技能，也可以输入 `/skills 检查总数`，将任务与所选技能一起提交。确认时会再次核对该技能是否仍然可用。取消会返回输入框。打印模式下，`/skills` 列出可用技能的名称和说明。

可以用 `/skill:<名称> [任务]` 直接加载技能。命令按最长的完整技能名匹配。例如，`Data` 与 `Data Tools` 同时存在时，`/skill:Data Tools 检查总数` 会加载 `Data Tools`。`.agents/skills` 或 `.virgo/skills` 下的项目技能优先于同名用户技能。项目技能列出位置后，模型即可读取其 `SKILL.md`。

在 **Workspace-Edit** 和 **Read-Only** 下，`VIRGO_HOME`（默认为 `~/.virgo`）中的私有用户技能会列出供用户运行的命令。运行命令即可加载技能说明。说明中的相对路径仍以私有技能目录为基准，如需使用配套文件，请将其提供到工作区。在 **No-Limit** 下，模型会收到用户技能的位置，可用普通文件工具读取。

## 向用户提问

在交互会话中，`ask_user` 可设置 `async: true` 显示问题并继续独立工作。用 `/answer <id> <回答或选项字母>` 回复。用 `/answer` 查看待答问题，用 `/answer cancel <id>` 撤回。已有待答问题时，再次调用 `ask_user` 会返回原问题的 ID，用户仍可继续回答。中断、切换会话或发送新消息时清除。只有当前界面可接收回答时，主 Agent 才会看到 `ask_user`。工具说明给出需要向用户澄清的条件。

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

对于 `mcp`、`todo` 和自定义 ID，受信任项目中的同名文件优先于用户文件，用户文件优先于随包实现。其余六个随包 ID 和配置键 `trustedProjects` 都是保留名称。自定义扩展遇到重名时需更换文件名。

## 处理用户输入

`input` 处理函数可以返回 `Handled(message)` 直接答复用户，操作完成且没有输出时可返回 `Handled()`。打印模式会将这条答复作为命令结果输出。返回 `Handled(message, is_error=True)` 可以拒绝输入，打印模式会将原因写入标准错误，并以状态码 1 退出。

## 迁移旧版设置和扩展

将 `plugins.<id>` 下的配置移至 `extensions.<id>`，包括网页扩展的 `searchEnabled`、`fetchEnabled` 和 `maxCalls`。旧列表中的名称如有 `.py` 后缀，先去掉后缀。将 `extensions.disabled` 列表中的每个扩展改为在对应 ID 下设置 `"enabled": false`，然后删除旧列表。删除旧的 `plugins` 和 `features` 配置段，包括空对象。如果还在使用 `features`，将 `diagnostics` 改为 `extensions.diagnostic_get.enabled`，搜索与抓取开关分别改为 `extensions.web.searchEnabled` 和 `extensions.web.fetchEnabled`。

在 Python 扩展中，构造只读工具时传入 `side_effect="read"`，构造会修改状态的工具时传入
`side_effect="write"`。`AgentTool` 的 `read_only` 构造参数已移除，检查工具时仍可读取
`read_only` 属性。

在 `AgentTool` 上直接提供发给模型的工具说明和参数声明。使用过 `i18n_key` 或 `i18n_values` 的扩展，应把最终文案写入声明。直接调用无参数的 `spec()`。原先用 `ctx.t(...)` 渲染界面控件的代码改用 `api.t(...)`。第三方工具声明和返回数据保留原文。

逐项说明工具参数，包括嵌套字段、可接受的值以及省略时的行为。将调用结果、影响后续操作的状态、输出 ID 和续读方式放在 `ToolResult.content`，模型才能收到。仅供界面展示的数据可放入 `ToolResult.details`。若工具返回空内容，Virgo 会报告调用已返回或失败，并说明工具未提供内容。

扩展工具执行失败时应设置 `ToolResult.is_error`，返回 JSON 时也一样。Anthropic 直接接收该标志。使用 OpenAI 兼容接口时，Virgo 会在发给模型的工具输出末尾附上失败标记。

整数参数在工具回调中为 Python `int`，包括 `1.0` 这样的 JSON 整数值。枚举校验区分布尔值和数值。可选字段允许 `null` 时，显式传入 `null` 会得到 `None`，省略字段则不会产生该键。对于显式声明为不可空的可选字段，传入的空占位符会被移除。扩展 MCP Schema 也会按声明的数值类型转换数字字符串，并按完整 Schema 校验结果。

路径等字符串参数要求传入字符串。数组参数接受数组或编码为 JSON 数组的字符串。工具若支持单项简写，可在 Schema 中声明该输入形式，或在工具的 `prepare_arguments` 回调中显式转换。服务商传来的工具参数含 JSON 语法错误时，工具不会启动。解析器能定位错误时，回执给出行号和列号，并省略参数原文。

## Todos（`todo`）

作为内置扩展默认启用，可在 **Read-Only** 和 **Workspace-Edit** 中直接更新会话清单。主模型获得
`todo_write` 工具，无 `/todos` 或 `/plan` 命令：

```json
{
  "explanation": "并行检查接口与调用方，再进行修改。",
  "todos": [
    {"step": "StepA", "content": "检查接口", "status": "in_progress"},
    {"step": "StepA", "content": "检查调用方", "status": "in_progress"},
    {"step": "StepB", "content": "完成修改", "status": "pending"}
  ]
}
```

每次调用完整替换列表，最多 64 项，每项内容和整个清单的说明分别最多 2,048 字符。每项必填 `content`、`status`；`step` 为可选阶段标签（按
`StepA` 到 `StepZ`，再到 `StepAA`、`StepAB` 等顺序推进），`explanation` 说明整个更新，
省略或为 `null` 时清除旧说明。同阶段可并行，工具不强制调度；允许多项同时处于
`in_progress`，空列表清空清单。

成功时，模型收到英文确认 `Todos updated.`。
完整状态保存在结果 `details`，归属原始会话和当前分支。若压缩移除了最新完整调用及成功结果，
且仍有事项未完成，请求中会完整保留最新状态，包括已完成项和说明。为保持提示词前缀缓存稳定，
该保留区段在当前压缩周期内保持不变（即使期间通过 `todo_write` 更新或清空清单），待下一次
压缩时再按最新状态刷新或清除；当前上下文窗口中更新的 `todo_write` 调用优先于该快照。上下文
压缩和恢复会话均保留状态，不向历史反复追加快照。全部完成或清空后在后续压缩中不再固定保留，
未完成事项不会强制触发下一轮模型调用。旧结果缺少 Step 时仍可正常读取，不推断分组。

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

扩展和 MCP 的一次工具回执共用 51,200 个 UTF-8 字节和 2,000 行文本预览预算，资源文本与结构化结果也计入预算。纯文本结果超限时，多个块可合并为一条完整记录。单独缩短的块各自附有输出 ID，图像按原始顺序保留。可在发起调用的会话中使用 `read_output` 按字节或行读取全文、搜索或读尾。
如果保存了多个块，压缩上下文或恢复会话后可用 `history_search` 查回各个输出 ID。MCP 错误文本在保存前会脱敏。`mcp_status` 列出因输入 Schema 无效而跳过的工具。缺少顶层 `"type": "object"` 会导致整份工具列表无法通过 SDK 校验。如果某台服务器的工具全部缺失，可用 `/mcp` 查看该服务器的错误。

MCP 工具调用和资源读取可内联返回 PNG、JPEG、GIF 和 WebP 图像，每张解码后最多 5 MiB。其他格式和超限图像会与其他二进制资源一样保留 MIME 信息，并提供 `encoding="base64"` 和可读取原始数据的 `output_id`。资源条目还保留 URI，并用 `image_index` 标识内联图像。若写入某个附件失败，回执会标明失败的附件，并保留其余可用内容和已保存的输出 ID。若 stdio 服务器在工具或资源请求期间断开，断开前写入的 stderr 尾部会脱敏并保存在错误回执及诊断记录中。

`/mcp` 命令始终可用，用于列出已配置服务器与工具数量；`/mcp reconnect` 重新加载 `mcp.json`
与 `settings.json`，失败时保留原有连接和工具。`mcp_status` 工具仅在配置了服务器时动态向模型
暴露（未配置时隐藏以节省工具上下文），读取本地状态而不联系服务器。

另见：[权限模式与审批](permissions.md) · [架构概览](../development/architecture.md) · [决策 004](../decisions/004-untrusted-project-config-isolation.md)

在同一条模型回复中，同一配置服务的两个工具都声明 `readOnlyHint: true` 时可以并发。资源读取和列表查询也按所选服务的只读调用处理。写入工具或未明确声明只读的工具会等待同服务之前的调用，返回后该服务的后续调用才能开始。不同服务的调用可以并发。

声明 MCP resources 能力的服务器提供 `list_mcp_resources`、`list_mcp_resource_templates` 和 `read_mcp_resource`。每次调用都指定服务器，将返回的 nextCursor 作为 cursor 获取下一页，并在同一服务器读取 URI。支持仅提供资源的服务器。

`read_mcp_resource` 的响应超过预算时会返回带有 `truncated=true` 的 JSON 预览。`shown_count` 是实际展示的条目数，`total_count` 是服务器返回的条目数。正文缩短的条目带有 `text_truncated=true`。将顶层 `output_id` 传给 `read_output`，从 `byte_offset=0` 开始即可读取完整资源 JSON，包括预览中省略的元数据。条目内的 `output_id` 指向该条目的 base64 数据，`image_index` 是图像在附件中从零开始的位置。资源含有图像附件时，纯文本模型会收到 `images_omitted=true`。

设置 `extensions.mcp.deferTools` 为 `true` 可在有 MCP 工具时启用 `tool_search`。每次按服务器、名称或描述搜索，最多可将五个匹配的工具加入后续模型请求。关键词支持子串匹配，也会按标识符中的单词检索。例如，`listReports`、`ListReports` 和 `list_reports` 都能找到同一项操作。每个运行时保留最近选中的 20 个不同工具。回执给出匹配总数，有后续页时提供偏移量。没有匹配项时保留先前的选择。服务器重连或完成启动后，目录中仍存在的已选工具使用最新定义，已下线工具从选择中移除。主 Agent 和每个子 Agent 各自在其运行时存续期间维护选择。新选中的工具最早可在该运行时的下一条模型回复中调用。调用仍遵循现有权限和配置指纹审批规则。默认直接提供所有已配置工具。
