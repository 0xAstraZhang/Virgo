# Virgo 扩展

[文档中心](../README.md) · [项目首页](../../../README.zh-CN.md) · [English](../../en/guides/extensions.md)

Virgo 在会话启动时通过统一的 `setup(api)` 接口加载 Python 扩展。内置扩展随包分发（位于
`virgo.extensions`），无需单独安装或复制；你也可以在 `~/.virgo/extensions/*.py`（或受信任项目的
`.virgo/extensions/*.py`）中新增自定义扩展，或使用同名文件覆盖内置扩展。

| 内置扩展 | 源码 | 用途 |
| --- | --- | --- |
| `mcp` | [src/virgo/extensions/mcp/__init__.py](../../../src/virgo/extensions/mcp/__init__.py) | 通过 stdio、Streamable HTTP 或旧版 SSE 连接 MCP 服务器并提供其工具 |
| `todo` | [src/virgo/extensions/todo.py](../../../src/virgo/extensions/todo.py) | 模型维护的清单（`todo_write`），支持可选执行阶段与压缩保留 |

## 优先级与禁用方式

扩展按文件主名（stem）解析，优先级为：

`内置扩展` < `~/.virgo/extensions/<name>.py` < 受信任 `.virgo/extensions/<name>.py`

- **覆盖内置扩展**：将自定义 `todo.py` 或 `mcp.py` 放到 `~/.virgo/extensions/`（或受信任项目的
  `.virgo/extensions/`）即可覆盖对应的内置扩展。
- **按名称禁用扩展**：在 `~/.virgo/settings.json`（或受信任 `.virgo/settings.json`）中配置
  `extensions.disabled`：

```json
{
  "extensions": {
    "disabled": ["todo", "mcp"]
  }
}
```

- **单次会话禁用全部扩展**：启动时传入 `--no-extensions`（同时跳过内置、用户及项目 Python 扩展；
  官方插件仍由 `plugins.<id>.enabled` 控制）。
- **项目信任边界**：项目级 `.virgo/extensions/`、`.virgo/mcp.json`、`mcpServers` 与
  `extensions` 配置需要通过用户级 `extensions.trustedProjects` 或
  `--trust-project-extensions` 显式信任。项目的提供商、Shell 与网页工具设置也遵循同一信任边界。
  详见[执行边界与沙箱](sandbox.md)。

## 迁移旧版设置和扩展

从 `settings.json` 中移除 `features`，空的 `features` 对象也要删除。仍受支持的开关迁移到
`plugins.<id>.enabled`。`features.diagnostics` 改用 `plugins.diagnostic_get.enabled`，`features.search`
和 `features.fetch` 分别改用 `plugins.web.searchEnabled` 和 `plugins.web.fetchEnabled`。启用任一网页工具时，
也要保持 `plugins.web.enabled` 启用。禁用 `todo` 或 `mcp` 等内置扩展时，使用 `extensions.disabled`。

在 Python 扩展中，构造只读工具时传入 `side_effect="read"`，构造会修改状态的工具时传入
`side_effect="write"`。`AgentTool` 的 `read_only` 构造参数已移除，检查工具时仍可读取
`read_only` 属性。

在 `AgentTool` 上直接提供发给模型的工具说明和参数声明。使用过 `i18n_key` 或 `i18n_values` 的扩展，应把最终文案写入声明。直接调用无参数的 `spec()`。原先用 `ctx.t(...)` 渲染界面控件的代码改用 `api.t(...)`。第三方工具声明和返回数据保留原文。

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

每次调用完整替换列表。每项必填 `content`、`status`；`step` 为可选阶段标签（按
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
`callTimeout` 可调整默认 300 秒的工具调用超时，`includeTools` / `excludeTools` 按 glob 模式过滤工具。

工具名为 `mcp__<server>__<tool>`。超长或冲突名称会追加确定性哈希后缀。
只读工具直接执行。可能修改状态的工具在 **Read-Only** 与 **Workspace-Edit** 下需要审批，在 **No-Limit** 下直接执行。
**始终允许**授权绑定到 SHA-256 指纹。stdio 指纹由展开后的命令、参数与环境变量覆盖项计算。
URL 指纹由规范化的传输类型、完整配置地址（含查询字符串），以及按小写名称排序的已展开请求头计算。
这些输入发生变化时，需要重新授权。

每个 MCP 文本块的上限为 51,200 个 UTF-8 字节和 2,000 行，嵌入资源中的文本及渲染为文本的
JSON 也按块计量。超过任一上限时，该块会显示预览和一个 `output_id`。在发起调用的会话中，
可用 `read_output` 通过 `pattern` 搜索、`tail=true` 读尾，或按行（`line_offset`/`line_limit`）/ 字节（`offset`/`limit`）分页查看该块的完整内容。限额内的文本块
和图像保留原始内容及顺序。

`/mcp` 命令始终可用，用于列出已配置服务器与工具数量；`/mcp reconnect` 重新加载 `mcp.json`
与 `settings.json`，失败时保留原有连接和工具。`mcp_status` 工具仅在配置了服务器时动态向模型
暴露（未配置时隐藏以节省工具上下文），读取本地状态而不联系服务器。

另见：[权限模式与审批](permissions.md) · [架构概览](../development/architecture.md) · [决策 004](../decisions/004-untrusted-project-config-isolation.md)
