# 架构概览

[文档中心](../README.md) · [项目首页](../../../README.zh-CN.md) · [English](../../en/development/architecture.md)

Virgo 在 `src/virgo/` 下按包层级组织静态可见的导入关系。这些边界支持模型适配、Agent 循环、执行护栏和会话运行时分别实现与测试。运行时装配、回调和共享资源仍需行为契约；这些行为由会话测试覆盖。

系统提示词的 `Platform` 行包含操作系统名称、版本标识和 Virgo 进程的运行架构。

## 包依赖分层

| 层级 | 包 / 模块 | 核心职责 |
| --- | --- | --- |
| **0. 叶子基础层** | `_gitignore`、`_win32`、`paths`、`i18n`、`diagnostics`、`execution_policy` | 支持 POSIX 字符类的策略安全 `.gitignore` 匹配、共享 Win32 绑定、配置路径与跨平台文件锁（`file_lock`、原地文件 `locked_file`、原子替换旁路锁 `sidecar_lock`）、启动语言读取、会话级本地化（`en`、`zh-CN`）、无 I/O 错误采集与脱敏，以及不依赖沙箱或运行时的 deny 优先 `PermissionPolicy` 与内置执行模式 |
| **1. 契约、进程与核心层** | `execution_types`、`process`、`ai`、`agent` | 执行契约与异常类型（`ExecutionContext`、`ProcessRequest`、`ProcessHandle`）、POSIX `HostProcess` 与 Windows `WindowsProcess` 原语、统一流式 LLM 适配层（`anthropic`、`openai`、`openai-responses`、`openai-codex`、`faux`）、OAuth/API 认证、模型目录，以及无状态 `run_loop` / `Agent` / `AgentTool` 编排（含同一回复中顺序调用之间的有界并发执行） |
| **2a. 执行叶子组件** | `file_access`、`output_store`、`sandbox` | 彼此独立的 Broker 文件 I/O（末级 `O_NOFOLLOW` + 原子 `os.replace`）、会话级 Broker 输出存储（`OutputStore`），以及各平台原生沙箱适配器（`bubblewrap`、macOS Seatbelt、Windows 标准 AppContainer） |
| **2b. 执行门面与工具** | `execution`、`tools` | `HostContext`、`SandboxContext` 和 `SandboxExecutor` 组合执行后端。`fs/`、`shell`/`bash`、`shell_diagnostics`、`output`/`output_text`/`read_output`、`web` 和 `web_fetch` 实现工具契约。 |
| **3. 会话运行时** | `harness` | `AgentSession`（组合 `ToolRegistry` 与 `ModelRegistry`）、`Runtime`、`EventBus`/`ExtensionAPI`（含通用请求预处理与回退钩子）、JSONL `SessionStore`、`ModeExecutionProvider`、`ResourceApprovals`/`ResourceRules`、`high_risk` 检查、Core 托管的 `JobManager`、SQLite `DiagnosticLog`、配置与信任加载、统一三层上下文压缩（`CompactionController` + `compaction_records`）、提示词组装、显式能力声明的 `UI` 接口及斜杠命令 |
| **4. 能力扩展层** | `extensions` | 7 个内置扩展通过 `setup(api)` 注册（`skills`、`ask_user`、`subagent`、`background`、`web`、`mcp`、`todo`）。 |
| **5. 交互呈现层** | `cli`、`__main__` | 命令行入口（`virgo.cli.main:main`）、逐行 REPL、Textual 全屏 TUI（`cli/tui/`）及非交互/JSON 输出界面 |

`tools.output_text` 定义文本预算并生成搜索摘录。`tools.read_output` 按行读取已保存的记录。运行时与全屏界面共用 `harness.transcript_records` 中的持久化流格式。

使用静态说明的内置工具通过 `AgentTool.builtin` 构造。工具所属模块声明参数类型、限制、必填字段和执行行为。英文工具词条提供标签和说明，包括嵌套参数的说明。每个请求获得一份工具声明副本。Virgo 自身生成的系统指令、续写提示、工具回执和后台任务通知使用英文。会话翻译器负责界面文本，包括 `ask_user` 显示给用户的选项提示。

### 依赖边界约束

通过 `tests/test_architecture_matrix.py` 及 `tests/harness/test_permission_modes_e2e.py` 的 AST 校验强制执行。导入提取覆盖 `Import` 和 `ImportFrom`，包括函数局部与 `TYPE_CHECKING` 语句，不解析动态导入、回调或共享状态依赖：

- **导入不能形成循环**：运行时包图和模块图无环，模块图加入 `TYPE_CHECKING` 边后仍无环。顶层与函数局部的运行时导入遵守包层级，Layer 0 额外禁止 `TYPE_CHECKING` 向上导入。`virgo.harness.contracts` 的 Layer-3 协议无同级导入。
- **纯策略与核心叶子**：`virgo.execution_policy` 不依赖 `virgo.sandbox`、`virgo.execution` 或 `virgo.harness`（Windows 沙箱能力探测归属 `virgo.execution`）；`virgo.ai` 与 `virgo.agent` 不导入 `execution*`、`process`、`file_access`、`output_store`、`sandbox`、`tools`、`harness`、`extensions` 或 `cli`。
- **特定同级导入边界**：在提取的图中，同级 AI 提供商家族（`anthropic`、OpenAI 系、`faux`）、执行叶子组件（`file_access`、`output_store`、`sandbox`）、内置工具族（`fs`、`shell`/`bash`、`web`、`web_fetch`）以及同级扩展之间无跨族运行时导入。
- **跨层契约**通过 `ExtensionAPI` 接入内置扩展，通过 `AgentSession` / `Runtime` 的公开方法接入 CLI。`ShellSelection` 接收可选的后台启动器，`JobManager` 通过注入的回调解析默认 Shell。请求回退会在调用扩展处理函数前检查服务商托管的操作是否已启动。

[`harness/extensions.py`](../../../src/virgo/harness/extensions.py)在装配时动态加载扩展，此类加载不在导入提取器范围内。[功能需求](functional-requirements.md)定义可观察结果，[功能验收](functional-acceptance.md)记录行为证据与适用边界。

## 核心工具与可选扩展

在 Workspace-Edit 模式下，启用内置扩展、有可用 Shell 且未配置外部工具时，主代理默认注册 18 个工具。每次请求会根据角色、界面、权限模式和网页后端选择实际声明的工具。

| 注册来源 | 主代理默认工具 | 可用条件 |
| --- | --- | --- |
| 会话核心（10 个） | `read`、`write`、`edit`、`glob`、`grep`、`present_file`、`read_output`、`compact_context`、`request_permissions`，以及 `bash` 或 `powershell` 二者之一 | `compact_context` 需要启用压缩，`request_permissions` 需要界面支持交互式提权。 |
| 内置扩展（8 个） | `ask_user`、`agent`、`job_output`、`job_list`、`job_kill`、`todo_write`、`web_search`、`web_fetch` | `ask_user` 需要交互式界面。服务商托管的网页能力可替代对应的客户端工具。配置 MCP 服务器可增加工具。 |

`extensions.<id>.enabled` 控制各扩展，`--no-extensions` 跳过所有可选实现。扩展初始化失败会回滚该扩展的注册。`ai/validate.py` 按内置工具使用的模式子集校验并转换参数类型。超出本地校验范围的 JSON Schema 关键字会透传，由外部工具或 MCP 服务器执行校验。

`read` 的文本页显示 `line:hh|text`，`grep` 的内容匹配行显示 `path:line:hh|excerpt`。`edit` 先在同一份原始快照上校验每项的 `start` 与可选的含尾端点 `end`，或插入位置 `after`，再应用 `content`。搜索目录且目录内没有禁止读取的根路径时，只查文件的 `glob` 和 `grep` 可使用系统 `rg`。其他目标及回退路径由遵守权限策略的 Python 实现处理。详见[执行接口](execution-interface.md)。

重复调用均成功、参数相同，且返回了完全相同、合计至少 512 个字符的纯文本块时，模型请求可以引用上下文中较早的结果。每次调用都会执行，结果写入会话日志。

内置 MCP 扩展负责发布工具和管理重连。`config` 校验端点并计算审批指纹，`connection` 管理 SDK 会话和执行中的调用，`transport` 管理 HTTP 连接和宿主进程管道。服务器同时返回摘要和结构化字段时，模型会收到两者。如果文本块已经包含同一个 JSON 对象，Virgo 只发送一份。

全屏界面的每个对话分别保存待处理的审批、输入表单和当前显示的请求。输入区空闲时，最早到达且仍待处理的审批优先。工作线程的应答与取消由桥接层负责。

全屏界面的 `@` 文件搜索在内存中保留一份工作区递归索引，保存路径名和目录标记。重新按名称搜索时，先核对工作区、受保护路径、目录元数据和 Git 忽略规则，再复用索引。扫描达到条目上限或忽略规则的路径经过符号链接时，重新遍历。运行 `uv run --no-sync python ci/measure_path_completion.py` 可在含 5 万个文件的工作区中测量候选匹配、从输入到候选就绪，以及到屏幕刷新的耗时。

## 运行时托管与任务隔离

当助手以 `length` 结束且没有发起工具调用时，Agent 循环会续写已有的可见片段，或请求给出简短答案或工具调用。如果后一种请求仍只得到空白或推理，且有可用工具，循环会提示尝试一个更小、可验证的步骤；否则以 `length` 结束。自动续跑仍以两次为上限。收到用户新输入后，恢复流程重新开始。用完本次运行的可用轮次时，Agent 会将运行中追加的输入及后续消息留在队列中，供调用方在下一次运行时投递。

- **`AgentSession` 与 `Runtime`**：`AgentSession` 持有用户设置、权限模式、扩展、持久化存储和 Core `JobManager`；`Runtime` 承载单条模型对话循环（主会话与子 Agent）。
- **不可变执行上下文**：每次任务启动时捕获原始的 `HostContext` 或 `SandboxContext` 以及锚定在当前分支叶节点的 `ExecutionOrigin`。子 Agent 与后台任务沿用该捕获上下文和分支归属，不受后续 UI 切换模式、分支或会话的影响。
- **后台任务管理。** `JobManager` 管理后台 Shell 和子代理运行，向发起对话发送完成通知并负责清理。用户可用 `/jobs` 查看后台任务，用 `/subagents` 查看可复用的子代理。

`bash` 或 `powershell` 接受 `command`、`workdir`、`timeout`，主代理启用后台执行时还可传入 `background`。前台调用返回命令结果。遇到可识别的沙箱错误时，`shell_diagnostics.py` 根据命令、输出和生效策略生成提示，附在回执末尾并写入 `details["boundary"]["hint"]`。后台启动时返回 `job_id` 和用于读取合并标准输出与标准错误的 `output_id`。

`job_list`、`job_output` 和 `job_kill` 适用于两类后台任务。向 `job_output` 传入单个 ID 可查看 Shell 输出尾部或子代理进度、结果；传入 ID 列表则返回已完成和仍在运行的任务。正数 `wait` 最长为 600 秒，任一所选任务完成、超时、调用取消或用户输入到达时结束等待。

每个任务 ID 只标识一次启动，在管理它的进程退出后失效。重新打开 Virgo 后，可用已保存的 `output_id` 读取保留的日志。

子代理继承父代理的模型请求预算和取消信号。其提示词最多包含发起分支中八条用户消息的摘录。一次运行结束后可续用已持久化的子对话，包括在上下文压缩或会话恢复后。

子代理在创建时锁定服务商和模型 ID，采用用户级 `subagents.model` 的配置或继承来源父代理的模型。子代理轨迹保存该选择，供续派及会话恢复使用。续派尚未记录锁定模型的旧轨迹时，沿用首条带服务商和模型 ID 的助手回复所用的模型。若没有这类回复，则锁定本次续派的父代理模型。重试及子代理上下文压缩的所有请求也使用锁定的模型。每次运行都会按锁定模型校验显式指定的 `subagents.effort`。未配置推理强度时，子代理继承兼容的父级档位，否则使用子模型的默认设置。

调用 `agent` 时传入 `read_only=true` 会将子代理限制为不含 Shell 的纯只读工具集（`side_effect="read"` 且排除 `request_permissions`），并在沙箱模式下将执行上下文单调收紧为只读文件权限，该模式在续派和会话恢复后保持锁定。每次调用沙箱工具时，授权按发起委派时的权限模式查询，涵盖会话授权和持久授权。只读子代理仅继承文件授权中的读取权限，Shell 网络授权和变更类外部工具授权均不生效。

前台 `agent` 返回子代理的回答和可复用的 `agent_id`。设置 `background=true` 时，启动回执包含 `agent_id` 和本次运行的 `job_id`。较长的后台回答会在完成通知中附带 `output_id`。子代理失败或取消时，回执会列出可用的近期工具结果。

Anthropic 适配器收到 `message_stop` 就结束这条消息，即使 HTTP 连接仍开着。Chat Completions 适配器将 DeepSeek 的 `insufficient_system_resource` 和 `aborted` 结束原因归为可重试的服务端中断。Responses 和 Codex 适配器将明确的 `context_length_exceeded` 错误归为上下文溢出。若服务商已开始执行托管工具，运行时会报告失败并跳过自动重放。

Codex 账号适配器的请求共享会话 HTTP 连接池。只有在账号、源和端点路径均相同时，才会回传 `__oailb` 和 `__cflb` 路由 Cookie。轮次状态还按运行时隔离。每个 I/O 任务读取自己的 HTTPS 事件流并关闭响应。协议终态事件可能先于 HTTP 响应体结束；正常完成时适配器会在有界且响应取消的短窗口内排空尾部块与 EOF 以复用长连接，并在清理完成后再返回结果或结束取消操作。

## 本地状态目录布局

默认情况下，Virgo 将用户数据保存在 `~/.virgo`（可通过 `VIRGO_HOME` 覆盖）：

| 路径 | 用途 |
| --- | --- |
| `settings.json`、`auth.json`、`mcp.json` | 用户设置、OAuth/API 凭据及用户级 MCP 服务器配置。更新设置和凭据时分别持有 `settings.lock` 和 `auth.lock`，覆盖读取、合并和原子替换全过程 |
| `AGENTS.md`、`SYSTEM.md`、`APPEND_SYSTEM.md` | 用户级提示词上下文与系统提示词覆盖（`SYSTEM.md` 仅替换 `main` 身份；`AGENTS.md` 与 `APPEND_SYSTEM.md` 同时作用于 `main` 和子代理） |
| `extensions/`、`skills/`、`prompts/` | 用户 Python 扩展、`SKILL.md` 技能及 Markdown 斜杠命令模板 |
| `sessions/<workspace-slug>/` | 位于限长的工作区目录（名称加 SHA-256 的前 24 个十六进制字符）下的追加写入 JSONL 会话树（`session`、`message`、`compaction`、`model_change`、`leaf`、`custom` 记录），带跨平台文件锁与恢复时截断尾部自动修复。清理空会话与向可能仍为空的日志追加记录时，共用工作区会话目录中的稳定锁。会话列表和工作区切换在读锁内计算文件内容哈希，复用已验证的会话元数据。从磁盘恢复时重新读取当前日志，为运行时重建对应分支 |
| `<session-dir>/outputs/` | `OutputStore` 的私有记录。`read_output` 接受 `output_id`、从 1 开始的 `offset` 和行数 `limit`，也可用 `tail` 查看末尾。`pattern` 和 `ignore_case` 用于检索整行。普通长行显示前 4,000 个字符并标出省略字符数。 |
| `logs/diagnostics.sqlite3` | `DiagnosticLog` 独立于会话日志保存错误。用户通过 `/diagnostics` 浏览记录或按错误 ID 查询。诊断查询仅作为用户命令提供。 |
| `permission-grants.sqlite3` | 持久化的**始终允许**资源授权（`resource_grants` 表，按 `(project, mode, resource, target)` 索引） |

保存用户默认值后，已加载的项目配置、环境变量与启动参数仍按原有优先级生效。通过 `/language`、`/model` 或 `/effort` 显式选择的值也会应用到当前会话。

SessionStore 统一分配会话目录，包含 `session.jsonl`、`outputs/` 和 `subagents/`。目录列表跳过旧版平铺日志。恢复沿用原目录，回收移动整个目录。摘要取自解析后工作区路径在文件系统中的实际拼写。按当前工作区查找的入口（`--continue`、纯文本 REPL 的 `/sessions` 以及不带路径参数的纯文本 `--resume`）仅读取新格式目录；全屏 TUI 全局会话选择器（`SessionStore.list_all`）仍会按各份日志记录的 `cwd` 枚举并打开旧格式目录中的会话，显式 `--resume <FILE>` 仍可直接恢复符合目录布局的旧会话。

分支记录写入失败时，系统在分支锁内将游标推进到保留在内存中的记录。释放分支锁和存储锁后，存储层才通知失败监听器，因此即使前台正在记录审批，也能上报后台错误。审计记录写入失败时，`request_permissions` 会在授权生效前退出。

主模型首次请求（含恢复会话后）和配置变化时，在适配器分派前追加 `custom/request_header`，记录提供方、模型、API、请求的推理强度、协议发送值、解析后的有效值及输出上限。用量继续记在助手消息上。

在原生 Windows 上，AppContainer 会话租约日志单独保存在 `%LOCALAPPDATA%\Virgo\sandbox-sessions\`（可通过 `VIRGO_WINDOWS_SANDBOX_STATE_DIR` 覆盖）。正常关闭和恢复过期会话使用相同的清理顺序。先撤销命令和根目录授权，再恢复受保护路径，最后移除驱动器映射和配置文件。清理失败时保留日志，供后续恢复使用。

另见：[执行接口](execution-interface.md) · [原生执行与性能验收](execution-acceptance.md) · [架构决策索引](../decisions/README.md)

## 评测遥测

真实模型对照评测的两组使用相同的模型与推理档位，包括压缩与回退调用。测量前固定两版提交、用例和验收标准，并在服务商请求边界核对实际发送的模型和推理档位。

打印模式（`-p --format json`）在关闭会话后追加带版本的 `run_telemetry` 记录。统一 AI 流接口在供应商派发边界观测模型请求，包括子 Agent、重试和压缩，与历史会话统计无关。构造完成的 HTTP 请求到达传输层发送钩子时计入遥测。每次请求记录 ID、用途、Agent、供应商、API、模型、推理强度、耗时、停止原因和供应商报告的 Usage（未知字段为 null）。Faux 为模拟调用，不提供实际 Token。输入总量包含缓存读写；供应商报告的推理 Token 是输出的子集。不推算费用。本地工具调用数包含被拒绝的调用，实际执行数排除未开始的调用；供应商托管工具不属于本地工具计数。缺少终态记录或记录不完整时，不能认定试验总量完整。初始化和执行时间仅覆盖 CLI 会话构造及提示词处理，不代表外部试验总耗时。已有会话历史 Usage 保留为独立的界面统计。

每条 JSON 记录携带进程级 `run_id`、递增序号 `seq` 和相对打印界面初始化时刻的单调时间 `elapsed_s`。每次模型尝试写入 `model_attempt_start`；已派发请求在派发和结束时分别写入 `model_call_start` 和 `model_call_end`，未派发的尝试以 `model_attempt_end` 结束。请求 ID 标识单次请求，`model_call_id` 和 `attempt` 关联同一次逻辑调用中的重试。已提交的裁剪和摘要压缩另写 `compaction` 事件。突然终止时，尝试或请求可能没有结束记录。时间间隔应在同一进程的时钟范围内计算。

对已派发的 HTTP 请求，`model_call_start.output_budget` 记录最终请求参数中的输出额度字段名和整数值。请求省略额度时，`field` 与 `value` 均为 null。模拟调用的预算为 null。结束时的 `model_call_end` 同时记录 `response_received`（是否收到 HTTP 响应头）与 `http_status`（收到的状态码或 null）。`run_telemetry.model_calls` 保留每次派发的同一组观测。

VIRGO_EVAL_ARTIFACTS 可指定产物根目录。设置、凭据和诊断数据库保存在 VIRGO_HOME。显式指定产物根目录时，--no-session 在 runs/<id>/ 下保留工具输出，不保存主对话日志。普通内存会话退出时清理临时输出。

持久会话的 HTTP 原始正文保存在 `responses/<尝试ID>.<响应序号>.body`。评测使用 `--no-session` 时在独立运行目录中保留正文。普通 `--no-session` 关闭采集。文件保存 HTTP 内容解码后的字节，包含 SSE 分隔符。每块数据先刷新到磁盘，再交由 SDK 解析。强制终止进程可能留下不完整事件。正文可能包含敏感模型输出，创建时使用私有权限。

每次尝试在请求发出前向所属主会话写入 `custom/model_attempt_start`。其中 `attempt_id` 对应正文文件名和打印事件 ID。重试沿用逻辑调用的 `model_call_id`，每次使用新的尝试 ID；同次尝试的多个 HTTP 响应从 1 开始编号。`custom/model_attempt_end` 记录观测到的结束原因，缺少结束记录时结果未知。
