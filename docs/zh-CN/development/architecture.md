# 架构概览

[文档中心](../README.md) · [项目首页](../../../README.zh-CN.md) · [English](../../en/development/architecture.md)

Virgo 在 `src/virgo/` 下按包层级组织静态可见的导入关系。这些边界支持模型适配、Agent 循环、执行护栏和会话运行时分别实现与测试。运行时装配、回调和共享资源仍需行为契约；这些行为由会话测试覆盖。

主代理和子代理都可用 `history_search` 在自己的分支中搜索用户和助手文本，包括压缩前的消息，可选 `ignore_case`、`offset` 和 `limit`。再用 `history_read` 按持久条目 ID 分页读取。主代理还可在两次调用中指定相同的 `agent_id` 以查看自己某个子代理的历史。工具输出可通过 `read_output` 读取。

历史搜索在 `matches` 数组中列出每次匹配和它在原文中的字符偏移。续页时，将顶层 `next_before_id` 作为 `before_id` 传入；若回执含 `next_match_index`，同时将其作为 `match_index` 传入，即可继续同一消息中的匹配。`history_read` 返回 `total_chars`，越界偏移会报错。

搜索按字节预算和请求的条数上限返回完整的命中项。若消息或工具回执的摘录超出前 8,192 个字符，可把命中项的 `read_offset` 直接作为 `history_read` 的 `offset`。即使按 Unicode 大小写折叠搜索，该偏移也指向原文中的摘录。

设置 `scope="tool_results"` 可检索已保存的工具回执文本。提供精确的 `tool_name` 时默认检索回执。`history_search` 和 `history_read` 会显示工具调用 ID、原调用的 `is_error`（未记录时为 null）和已记录的主 `output_id`。若要检索历史查询工具自身的调用或回执，请显式指定其工具名。若一个回执引用多个保存的输出，`output_ids` 先列主 ID，再按内容顺序列出其余 ID。L1 压缩的占位文本保留主 ID 和附加记录数。没有保存输出时，占位文本会通过可用的历史条目 ID 指向原始回执。可在所属会话中用 `read_output` 分页读取每条记录，恢复会话后也同样适用。如果历史查询结果本身被截断，预览会提供完整 JSON 的保存记录 ID。检索原始工具调用参数时，在两个历史工具中都指定 `scope="tool_calls"`。即使搜索时过滤了调用，`match_offset` 也指向完整调用文本中的命中位置；若返回 `read_offset`，可用它定位摘录开头。
系统提示词的 `Platform` 行包含操作系统名称、版本标识和 Virgo 进程的运行架构。

## 包依赖分层

| 层级 | 包 / 模块 | 核心职责 |
| --- | --- | --- |
| **0. 叶子基础层** | `_gitignore`、`_win32`、`paths`、`i18n`、`diagnostics`、`execution_policy` | 支持 POSIX 字符类的策略安全 `.gitignore` 匹配、共享 Win32 绑定、配置路径与跨平台文件锁（`file_lock`、原地文件 `locked_file`、原子替换旁路锁 `sidecar_lock`）、启动语言读取、会话级本地化（`en`、`zh-CN`）、无 I/O 错误采集与脱敏，以及不依赖沙箱或运行时的 deny 优先 `PermissionPolicy` 与内置执行模式 |
| **1. 契约、进程与核心层** | `execution_types`、`process`、`ai`、`agent` | 执行契约与异常类型（`ExecutionContext`、`ProcessRequest`、`ProcessHandle`）、POSIX `HostProcess` 与 Windows `WindowsProcess` 原语、统一流式 LLM 适配层（`anthropic`、`openai`、`openai-responses`、`openai-codex`、`faux`）、OAuth/API 认证、模型目录，以及无状态 `run_loop` / `Agent` / `AgentTool` 编排（含同一回复中顺序调用之间的有界并发执行） |
| **2a. 执行叶子组件** | `file_access`、`output_store`、`sandbox` | 彼此独立的 Broker 文件 I/O（末级 `O_NOFOLLOW` + 原子 `os.replace`）、会话级 Broker 输出存储（`OutputStore`），以及各平台原生沙箱适配器（`bubblewrap`、macOS Seatbelt、Windows 标准 AppContainer） |
| **2b. 执行装配门面与工具** | `execution`、`tools` | 统一组合门面（`HostContext`、`SandboxContext`、`SandboxExecutor`、`is_windows_sandbox_supported`、`default_execution_mode`）及核心工具实现（`fs/`、`shell_env`/`shell`/`shell_diagnostics`/`bash`、`output`、`web`、`web_fetch`） |
| **3. 会话运行时** | `harness` | `AgentSession`（组合 `ToolRegistry` 与 `ModelRegistry`）、`Runtime`、`EventBus`/`ExtensionAPI`（含通用请求预处理与回退钩子）、JSONL `SessionStore`、`ModeExecutionProvider`、`ResourceApprovals`/`ResourceRules`、`high_risk` 检查、Core 托管的 `JobManager`、SQLite `DiagnosticLog`、配置与信任加载、统一三层上下文压缩（`CompactionController` + `compaction_records`）、提示词组装、显式能力声明的 `UI` 接口及斜杠命令 |
| **4. 能力扩展层** | `extensions` | 通过 `setup(api)` 加载八个随包扩展（`diagnostic_get`、`skills`、`ask_user`、`subagent`、`background`、`web`、`mcp`、`todo`） |
| **5. 交互呈现层** | `cli`、`__main__` | 命令行入口（`virgo.cli.main:main`）、逐行 REPL、Textual 全屏 TUI（`cli/tui/`）及非交互/JSON 输出界面 |

文件 grep 和已保存输出搜索通过 `tools.output_text` 共用匹配上下文与限长摘录。文件工具负责文件权限，`tools.read_output` 负责输出记录的分页、字节范围与续读游标。运行时与全屏转录界面通过 `harness.transcript_records` 共用持久化流事件的格式。

使用静态说明的内置工具通过 `AgentTool.builtin` 构造。工具所属模块声明参数类型、限制、必填字段和执行行为。英文工具词条提供标签和说明，包括嵌套参数的说明。每个请求获得一份工具声明副本。Virgo 自身生成的系统指令、续写提示、工具回执和后台任务通知使用英文。会话翻译器负责界面文本，包括 `ask_user` 显示给用户的选项提示。

### 依赖边界约束

通过 `tests/test_architecture_matrix.py` 及 `tests/harness/test_permission_modes_e2e.py` 的 AST 校验强制执行。导入提取覆盖 `Import` 和 `ImportFrom`，包括函数局部与 `TYPE_CHECKING` 语句，不解析动态导入、回调或共享状态依赖：

- **导入不能形成循环**：运行时包图和模块图无环，模块图加入 `TYPE_CHECKING` 边后仍无环。顶层与函数局部的运行时导入遵守包层级，Layer 0 额外禁止 `TYPE_CHECKING` 向上导入。`virgo.harness.contracts` 的 Layer-3 协议无同级导入。
- **纯策略与核心叶子**：`virgo.execution_policy` 不依赖 `virgo.sandbox`、`virgo.execution` 或 `virgo.harness`（Windows 沙箱能力探测归属 `virgo.execution`）；`virgo.ai` 与 `virgo.agent` 不导入 `execution*`、`process`、`file_access`、`output_store`、`sandbox`、`tools`、`harness`、`extensions` 或 `cli`。
- **特定同级导入边界**：在提取的图中，同级 AI 提供商家族（`anthropic`、OpenAI 系、`faux`）、执行叶子组件（`file_access`、`output_store`、`sandbox`）、内置工具族（`fs`、`shell`/`bash`、`web`、`web_fetch`）以及同级扩展之间无跨族运行时导入。
- **显式跨边界契约**：受检查的仓库内扩展使用 `ExtensionAPI`，不直接访问 `api.session` 或私有 `runtime._*`/`session._*`；受信任第三方 Python 扩展不受此源码扫描隔离。`ShellSelection` 接收 `JobManager` 推送的可选 `BackgroundLauncher`，后者经注入回调解析默认 Shell。请求扩展回退使用 `ExtensionAPI.add_request_fallback(..., matches=...)`。Runtime 在调用任何已注册的回退处理器之前检查提供商托管工作是否已经启动；已启动托管工作的失败请求不会自动重放。诊断查询声明提供候选名称；新工具结果、待投递通知、检查点与后台投影从当前运行时实际暴露工具中选择名称，不重写历史引用。`cli` 使用 `AgentSession`/`Runtime` 公共门面（`observe_events`、`attach_ui`/`detach_ui`、`cancel_signal`、`has_runnable_wakeups`、`run_concurrent_command`）。

[`harness/extensions.py`](../../../src/virgo/harness/extensions.py)在装配时动态加载扩展，此类加载不在导入提取器范围内。[功能需求](functional-requirements.md)定义可观察结果，[功能验收](functional-acceptance.md)记录行为证据与适用边界。

## 核心工具与可选扩展

会话直接装配核心工具，并按配置加载可选扩展。

| 层级 | 加载方式与清单 | 禁用与覆盖规则 | 故障隔离 |
| --- | --- | --- | --- |
| **核心工具** | 在 `AgentSession.__init__` 中直接装配（经 `harness/core_tools.py`、`harness/execution.py` 与 `harness/shell_commands.py`）：`current_time`（主机本地日期、时间、星期、时区名和 UTC 偏移）、`session_info`、`compact_context`、`history_search`、`history_read`、`read`、`write`、`edit`、`glob`、`grep`、`present_file`（显示可读本地文件经核验的绝对路径）、`read_output`、`bash`/`powershell`，以及 `request_permissions`（无法交互审批时自动隐藏） | 不允许按文件名覆盖 | 核心初始化失败直接中止启动 |
| **可选扩展** | `load_extensions()` 通过 `setup(api)` 加载随包、用户和受信任项目的扩展 | `extensions.<id>.enabled` 逐项控制，`--no-extensions` 跳过全部。自定义文件可覆盖 `mcp`、`todo` 和用户自定义实现 | 加载失败时回滚该扩展的注册。关闭 `background` 时，Shell 和子代理工具省略后台参数 |

Virgo 构造模型请求时，会检查最近一条用户消息之后仍在上下文中的成功回执。如果同一工具用相同参数再次执行，且返回的纯文本块逐块一致、合计至少 512 个字符，模型可以收到对前一次完整结果的引用。对于已保存输出的分页，游标块和正文都必须相同。含图片、引文或服务商注解的结果仍按对应模型的协议呈现。每次调用仍实际执行，会话日志保留原文。模型还会看到成功前台 Shell 命令的退出码，以及耗时达到 10 秒的工具所报告的执行时间。

内置 MCP 扩展负责发布工具和管理重连。`config` 校验端点并计算审批指纹，`connection` 管理 SDK 会话和执行中的调用，`transport` 管理 HTTP 连接和宿主进程管道。服务器同时返回摘要和结构化字段时，模型会收到两者。如果文本块已经包含同一个 JSON 对象，Virgo 只发送一份。

全屏界面的每个对话分别保存待处理的审批、输入表单和当前显示的请求。输入区空闲时，最早到达且仍待处理的审批优先。工作线程的应答与取消由桥接层负责。

全屏界面的 `@` 文件搜索在内存中保留一份工作区递归索引，保存路径名和目录标记。重新按名称搜索时，先核对工作区、受保护路径、目录元数据和 Git 忽略规则，再复用索引。扫描达到条目上限或忽略规则的路径经过符号链接时，重新遍历。运行 `uv run --no-sync python ci/measure_path_completion.py` 可在含 5 万个文件的工作区中测量候选匹配、从输入到候选就绪，以及到屏幕刷新的耗时。

## 运行时托管与任务隔离

当助手以 `length` 结束且没有发起工具调用时，Agent 循环会续写已有的可见片段，或请求给出简短答案或工具调用。如果后一种请求仍只得到空白或推理，且有可用工具，循环会提示尝试一个更小、可验证的步骤；否则以 `length` 结束。自动续跑仍以两次为上限。收到用户新输入后，恢复流程重新开始。用完本次运行的可用轮次时，Agent 会将运行中追加的输入及后续消息留在队列中，供调用方在下一次运行时投递。

- **`AgentSession` 与 `Runtime`**：`AgentSession` 持有用户设置、权限模式、扩展、持久化存储和 Core `JobManager`；`Runtime` 承载单条模型对话循环（主会话与子 Agent）。
- **不可变执行上下文**：每次任务启动时捕获原始的 `HostContext` 或 `SandboxContext` 以及锚定在当前分支叶节点的 `ExecutionOrigin`。子 Agent 与后台任务沿用该捕获上下文和分支归属，不受后续 UI 切换模式、分支或会话的影响。
- **Core 托管后台任务**：`JobManager` 统一负责后台任务的生命周期、完成通知与清理；`background` 和 `subagent` 扩展只提供模型工具（`job_list`、`job_output`、`job_input`、`job_kill`、`agent`、`agent_send`、`agent_wait`、`agent_list`）及 `/jobs`、`/subagents` 命令。面向进程域扩展工具（如 `job_input`）的高风险检查通过通用 `AgentTool.risk_input` 钩子解耦，不在 `harness/execution.py` 中硬编码扩展工具名。

后台 Shell 命令启动时返回 `job_id` 和可读取实时标准输出、标准错误的 `output_id`。`job_output` 展示已捕获的字节数和有限长度的末尾预览。后台 Shell 运行期间，再次查询会返回距上次查询新增的字节数。增量为零时，回执通常只给出输出 ID 和完成通知提示。单任务等待被中断时，回执同时给出末尾预览和等待结果。进程运行期间可用 `read_output` 对同一份日志分页或搜索。后台子代理运行时返回本次运行已收到的工具结果数，以及最近一次观察到的工具请求或结果。最终答复或失败原因在任务结束时可用。后台任务会投递一次完成结果。设置了 `yield_time` 的 Shell 启动调用可在回执中直接领取该结果。Shell 等待启动和写入输入的回执共用同一个前向字节游标，查询末尾预览和完成通知均独立于该游标。`job_output` 省略 `wait` 会立即返回快照，传入正数则等待任务结束，最多 600 秒。等待到期时任务可继续运行。Shell 命令的 `timeout` 控制运行时限。前台调用和设置了 `yield_time` 的调用默认都是 300 秒，只有显式指定 `background=true` 才没有默认运行时限。在 `id` 中传入多个任务 ID 可在同一个超时期限内等待任一任务结束。返回已结束的所选任务 ID 和状态，读取具体输出时传入单个 ID。 来源会话有待处理的用户输入时，单任务或多任务等待会提前返回 `wait_ended: "user_input"`。后台任务继续运行，用户消息在本批工具返回后交给模型。

每个任务 ID 只标识一次启动，在管理它的进程退出后失效。重新打开 Virgo 后，可用已保存的 `output_id` 读取保留的日志。

子代理继承父代理的模型请求预算和取消信号。单次运行和多次续派的助手轮数均无限制。父代理可在任务完成或上下文压缩后继续同一条子对话。每次运行都会从来源分支的用户消息中提取有界的只读 `<originating_user_instructions>` 区块注入子代理系统提示词（保留压缩前消息及超长消息的首尾内容），在不复制父代理助手回复和工具输出的前提下让用户级禁令持续生效。区块最多收录八条消息摘录。转义后的 JSON、区块标签、说明文字和省略提示均计入 2,000 个估算 token 的上限。

前台子任务是本次交付所必需的。`agent_wait` 在 `all` 模式（默认）下省略 `timeout` 时，也会将选中的子任务列为必需。单次调用最多等待 600 秒；等待到期、用户插话或子代理提问后，这些子任务仍是交付所需。取消本次等待、显式指定 `timeout` 或使用 `mode="any"` 时，各子任务原有的交付要求保持有效。打印模式收尾时，可选工作受默认 600 秒空闲期限约束，主代理仍可在期限后收到并处理必需子任务的结果。若剩余必需子任务都在等待答复，且主代理收到问题后结束，打印模式会报告待答问题的 ID 并以错误状态退出。

子代理在创建时锁定服务商和模型 ID，采用用户级 `subagents.model` 的配置或继承来源父代理的模型。子代理轨迹保存该选择，供续派及会话恢复使用。续派尚未记录锁定模型的旧轨迹时，沿用首条带服务商和模型 ID 的助手回复所用的模型。若没有这类回复，则锁定本次续派的父代理模型。重试及子代理上下文压缩的所有请求也使用锁定的模型。每次运行都会按锁定模型校验显式指定的 `subagents.effort`。未配置推理强度时，子代理继承兼容的父级档位，否则使用子模型的默认设置。

调用 `agent` 时传入 `read_only=true` 会将子代理限制为不含 Shell 的纯只读工具集（`side_effect="read"` 且排除 `request_permissions`），并在沙箱模式下将执行上下文单调收紧为只读文件权限，该模式在续派和会话恢复后保持锁定。每次调用沙箱工具时，授权按发起委派时的权限模式查询，涵盖会话授权和持久授权。只读子代理仅继承文件授权中的读取权限，Shell 网络授权和变更类外部工具授权均不生效。

前台委派完成时会返回子代理的回答、可复用的 `agent_id` 及本次执行的 `job_id`。子代理提问或收到新的用户输入时，可提前将控制权交还父代理，原执行仍可继续。长回答在首屏保留该 ID，全文可用 `read_output` 读取。后台启动回执分别标明可复用的子代理和本次运行的任务 ID。长完成通知预览开头，同时给出本次运行的 `job_id` 和完整结果的 `output_id`。重新打开持久化会话时仍可用该 `output_id` 读取全文。子代理根据本次运行的日志统计成功回执中的轮数。失败或取消时，回执列出最近的工具结果，包括上下文压缩前成功编辑或写入的路径。已结束的后台任务收到停止请求时返回其终态。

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
| `<session-dir>/outputs/` | Broker 私有的 `OutputStore` 输出存储（`out_<12-hex>`、通过 `read_output` 支持模式搜索、尾部读取、按行分页及按 UTF-8 字符边界字节分页、随会话回收清理） |
| `logs/diagnostics.sqlite3` | WAL 模式持久化诊断错误库（与会话存储故障隔离；通过 `diagnostic_get` 向模型暴露当前运行时范围的诊断证据） |
| `permission-grants.sqlite3` | 持久化的**始终允许**资源授权（`resource_grants` 表，按 `(project, mode, resource, target)` 索引） |

保存用户默认值后，已加载的项目配置、环境变量与启动参数仍按原有优先级生效。通过 `/language`、`/model` 或 `/effort` 显式选择的值也会应用到当前会话。

SessionStore 统一分配会话目录，包含 `session.jsonl`、`outputs/` 和 `subagents/`。目录列表跳过旧版平铺日志。恢复沿用原目录，回收移动整个目录。摘要取自解析后工作区路径在文件系统中的实际拼写。按当前工作区查找的入口（`--continue`、纯文本 REPL 的 `/sessions` 以及不带路径参数的纯文本 `--resume`）仅读取新格式目录；全屏 TUI 全局会话选择器（`SessionStore.list_all`）仍会按各份日志记录的 `cwd` 枚举并打开旧格式目录中的会话，显式 `--resume <FILE>` 仍可直接恢复符合目录布局的旧会话。

主代理可通过 `session_info` 获取与 `/session` 相同的会话 ID 和轨迹文件路径。仅保存在内存中的会话返回空路径（`null`）。 同时返回模型上下文窗口和估算的剩余 token 数，窗口未知时两项均为 null。

分支记录写入失败时，系统在分支锁内将游标推进到保留在内存中的记录。释放分支锁和存储锁后，存储层才通知失败监听器，因此即使前台正在记录审批，也能上报后台错误。审计记录写入失败时，`request_permissions` 会在授权生效前退出。

主模型首次请求（含恢复会话后）和配置变化时，在适配器分派前追加 `custom/request_header`，记录提供方、模型、API、请求的推理强度、协议发送值、解析后的有效值及输出上限。用量继续记在助手消息上。

在原生 Windows 上，AppContainer 会话租约日志单独保存在 `%LOCALAPPDATA%\Virgo\sandbox-sessions\`（可通过 `VIRGO_WINDOWS_SANDBOX_STATE_DIR` 覆盖）。正常关闭和恢复过期会话使用相同的清理顺序。先撤销命令和根目录授权，再恢复受保护路径，最后移除驱动器映射和配置文件。清理失败时保留日志，供后续恢复使用。

另见：[执行接口](execution-interface.md) · [原生执行与性能验收](execution-acceptance.md) · [架构决策索引](../decisions/README.md)

## 评测遥测

真实模型对照评测的两组使用相同的模型与推理档位，包括压缩与回退调用。测量前固定两版提交、用例和验收标准，并在服务商请求边界核对实际发送的模型和推理档位。

打印模式（`-p --format json`）在关闭会话后追加带版本的 `run_telemetry` 记录。统一 AI 流接口在供应商派发边界观测模型请求，包括子 Agent、重试和压缩，与历史会话统计无关。构造完成的 HTTP 请求到达传输层发送钩子时计入遥测。每次请求记录 ID、用途、Agent、供应商、API、模型、推理强度、耗时、停止原因和供应商报告的 Usage（未知字段为 null）。Faux 为模拟调用，不提供实际 Token。输入总量包含缓存读写；供应商报告的推理 Token 是输出的子集。不推算费用。本地工具调用数包含被拒绝的调用，实际执行数排除未开始的调用；供应商托管工具不属于本地工具计数。缺少终态记录或记录不完整时，不能认定试验总量完整。初始化和执行时间仅覆盖 CLI 会话构造及提示词处理，不代表外部试验总耗时。已有会话历史 Usage 保留为独立的界面统计。

每条 JSON 记录携带进程级 `run_id`、递增序号 `seq` 和相对打印界面初始化时刻的单调时间 `elapsed_s`。每次模型尝试写入 `model_attempt_start`；已派发请求在派发和结束时分别写入 `model_call_start` 和 `model_call_end`，未派发的尝试以 `model_attempt_end` 结束。请求 ID 标识单次请求，`model_call_id` 和 `attempt` 关联同一次逻辑调用中的重试。已提交的裁剪和摘要压缩另写 `compaction` 事件。突然终止时，尝试或请求可能没有结束记录。时间间隔应在同一进程的时钟范围内计算。

对已派发的 HTTP 请求，`model_call_start.output_budget` 记录最终请求参数中的输出额度字段名和整数值。请求省略额度时，`field` 与 `value` 均为 null。模拟调用的预算为 null。`run_telemetry.model_calls` 保留每次派发的同一项观测。

VIRGO_EVAL_ARTIFACTS 可指定产物根目录。设置、凭据和诊断数据库保存在 VIRGO_HOME。显式指定产物根目录时，--no-session 在 runs/<id>/ 下保留工具输出，不保存主对话日志。普通内存会话退出时清理临时输出。

持久会话的 HTTP 原始正文保存在 `responses/<尝试ID>.<响应序号>.body`。评测使用 `--no-session` 时在独立运行目录中保留正文。普通 `--no-session` 关闭采集。文件保存 HTTP 内容解码后的字节，包含 SSE 分隔符。每块数据先刷新到磁盘，再交由 SDK 解析。强制终止进程可能留下不完整事件。正文可能包含敏感模型输出，创建时使用私有权限。

每次尝试在请求发出前向所属主会话写入 `custom/model_attempt_start`。其中 `attempt_id` 对应正文文件名和打印事件 ID。重试沿用逻辑调用的 `model_call_id`，每次使用新的尝试 ID；同次尝试的多个 HTTP 响应从 1 开始编号。`custom/model_attempt_end` 记录观测到的结束原因，缺少结束记录时结果未知。
