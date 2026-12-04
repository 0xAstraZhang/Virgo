# 执行接口

[文档中心](../README.md) · [项目首页](../../../README.zh-CN.md) · [English](../../en/development/execution-interface.md)

执行层是分层组织的核心基础设施，由基础模块 `virgo._win32`、`virgo.execution_policy`、`virgo.execution_types`、`virgo.process`，彼此独立的执行叶子（`virgo.file_access`、`virgo.output_store`、`virgo.sandbox`）以及统一装配门面 `virgo.execution` 组成。会话负责选择 **Read-Only**、**Workspace-Edit** 或 **No-Limit**（`execution.mode`），并为发起任务捕获不可变的执行上下文（`HostContext` 或 `SandboxContext`）。子任务与延迟任务沿用该捕获上下文，而非读取当前活跃的 UI 会话状态。

Windows 后端使用 pywin32 查询系统资源并管理句柄。Virgo 负责授权与清理规则，在写入可继承的 DACL 时保留原始 ACL 条目。

`ModeExecutionProvider` 选择 Host 或沙箱执行，并为每次调用解析上下文。主代理的 `ShellTool` 暴露选定的 `bash` 或 `powershell`。仅 `command` 必填。`workdir` 相对本次任务目录解析，沿用工作区的权限；显式目录无效时会在启动前返回 `invalid_workdir`。`timeout` 接受不超过 3,600 的正数，单位为秒。启用后台任务时，主代理可传入 `background`。子代理的 Shell 调用在前台执行。

在 POSIX 上，Shell 按 `bash`、`zsh`、`sh`、`dash`、`pwsh` 的优先顺序，从已发现的解释器中自动选择。启用 Host 版本探测时，Virgo 通过 `pwsh -Version` 查询 PowerShell 7 的版本，通过 `$PSVersionTable.PSVersion` 查询 Windows PowerShell 的版本。关闭版本探测时，PowerShell 工具说明给出两种原生命令退出行为。支持 `$PSNativeCommandUseErrorActionPreference` 的引擎（7.4 起默认具备此能力）遇到原生命令失败会停止执行。其余引擎传递最后一次原生命令的退出码。Shell 合并标准输出与标准错误。非交互命令的标准输入直接返回 EOF。POSIX Shell 使用标准非交互参数执行（`bash --noprofile --norc -c`、`zsh -f -c`、`sh -c`），不默认启用 `-e` 或 `pipefail`。

前台命令等待退出或取消，默认超时为 120 秒；前台命令退出时会终止整个进程树（包括通过 `&` 启动的后台子进程）。遇到非零退出码时，`shell_diagnostics.py` 根据生效的沙箱策略和错误输出判断可能原因，例如网络受限或写入路径受限。匹配到的提示会附在结果正文中，并写入 `details["boundary"]["hint"]`。

Shell 使用 `background=true` 时，启动后返回 `job_id` 和实时日志的 `output_id`（请勿重定向 stdout，以便 `job_output` 和 `read_output` 捕获输出）。未设置超时时，命令可运行至完成或取消。前台 `agent` 返回子代理的回答和可复用的 `agent_id`，后台 `agent` 的启动回执包含 `agent_id` 和 `job_id`。

发起任务的主对话可用 `job_list` 列出这两类后台任务，用 `job_output` 查看状态或输出，用 `job_kill` 请求取消。`job_output(id, wait=0)` 立即返回快照。传入单个 ID 返回精简单行标题和有长度限制的预览，传入 1–64 个 ID 则返回 `completed` 和 `pending` 两组。正数 `wait` 最长 600 秒，任一所选任务完成即返回，用户输入或取消也会提前结束等待。等待超时后任务继续运行，完成通知发往原对话。

## 策略与进程启动

- `virgo.execution_policy.PermissionPolicy` 是 Broker 文件工具与原生 Shell 沙箱共用的单一 deny-first 策略数据模型。核心策略定义（`ExecutionMode`、`DEFAULT_MODES`、`HOST_MODE`、`PermissionSnapshot`、`PROTECTED_NAMES = (".virgo",)`、`PRIVATE_HOME_RELATIVES`、`default_private_paths`、`default_deny_rules`、`filter_sandbox_environment`）作为纯叶子模块不导入 `virgo.sandbox`、`virgo.execution` 或 `virgo.harness`；平台默认模式探测（`is_windows_sandbox_supported()`、`default_execution_mode()`）与 `HostContext`/`SandboxContext`/`SandboxExecutor` 装配位于 `virgo.execution`。针对私有凭据路径的硬性读拒绝不可覆盖（`hard_denied`），而针对项目 `.virgo` 的可确认写拒绝可在用户明确授权后通过 `policy.grant(...)` 放行。
- `virgo.execution_types` 定义共享执行契约（`ExecutionContext`、`ProcessRequest`、`ProcessHandle`、`ExecutionUnavailable`、`ExecutionFailed`、`ExecutionCancelled`、`FileAccessDenied` 及环境辅助函数），`virgo.process` 提供 POSIX `HostProcess` 与 Windows `WindowsProcess` 托管原语，避免与 `virgo.execution` 或 `virgo.tools` 产生循环依赖。
- `SandboxExecutor.run_process(request, context, cancellation)` 负责启动受管理的 Shell 命令和 Host stdio MCP 服务器。`ProcessRequest` 显式声明 `argv`、`cwd`、基础 `env`、经过校验的可选 `env_overrides` 与标准流。无限制上下文（包括 No-Limit Shell 与通过 `HostContext.unrestricted` 启动的 Host stdio MCP 服务器）直接在宿主执行，不探测原生沙箱后端。
- 原生 Shell 适配器将 `PermissionPolicy` 编译到各平台后端：
  - **Linux（`bubblewrap`）**：`--ro-bind / /` 宽只读宿主视图、遮蔽 `private_paths`、丢弃 Linux capabilities、`--info-fd` 启动确认，且不依赖 `libseccomp`。 启动器须返回完整的 JSON 对象，包含正整数子进程 PID。回执残缺、无效，或管道为空且未确认启动器拒绝执行时，系统报告执行结果未知、可能已产生影响，并禁止重放。
  - **macOS（Seatbelt）**：直接使用 `/usr/bin/sandbox-exec`（每个执行器仅探测一次）配合 `HostProcess` 进程组托管。
  - **原生 Windows（标准 AppContainer `windows-appcontainer`）**：支持 NTFS 与 ReFS Dev Drive、会话级单 SID 与单次 OS 传播的 `SetNamedSecurityInfoW` 可继承 ACE、自动为 `.venv` 底层 Python 与用户自有 `PATH` 工具链授予只读 ACE、对未获批 `.virgo` 调用 `protect_readonly_path()`、在祖先目录缺少 `S-1-15-2-1` 时映射会话内 `DefineDosDeviceW` 虚拟盘符、预写 JSON 崩溃恢复日志，以及直接 `CreateProcessW` + `WindowsProcess` 关闭即终止的 Job Object 托管。
- 启动确认、取消、进程树清理与禁止自动重放诊断均由这些后端实现负责。不可用的原生边界绝不会静默回退到 Host（交互式 Shell 会话可在载荷启动前向用户请求一次性的显式 No-Limit 回退）。载荷释放后的任何失败（`ExecutionFailed`）绝不会触发自动重放。

## 同一条模型回复中的工具调度

每次模型请求都记录准备完成后的工具名称和参数 schema。重试或回退时重新准备。Virgo 按产生该回复的请求分发工具调用，未知工具回执列出该次请求声明的名称。如果工具实现在批次准入前已卸载或被替换，Virgo 会在启动调用前返回不可用回执。通过预检后，整批沿用当时绑定的工具实现。

Virgo 按提交顺序根据工具实现和请求中声明的模式检查调用。钩子修改参数后会再次校验。`ai/validate.py` 处理内置模式子集，包括类型、必填字段、取值范围、枚举和 `anyOf`。扩展的 JSON Schema 关键字由外部工具或 MCP 服务器处理。获准执行的 Shell、`ask_user` 和 `request_permissions` 等串行工具会等待先前调用结束，再独立运行。后台 Shell 返回启动回执后，后续调用即可继续。

在两个顺序调用之间，只要有空位，Virgo 就调度依赖已满足的调用。`AgentConfig.max_parallel` 默认为 8，限制同批同时运行的调用数。一次回复可以提交超过该上限的调用。文件冲突和对同一 MCP 服务的调用可能形成段内依赖。每项工具完成时 UI 即收到结果，下一次模型请求会按提交顺序一次收到整批结果。

普通工具报错后，后续调用继续执行。`request_permissions` 失败会跳过同一回复中的所有后续进程调用，即使中间隔有其他工具。取消时，正在运行的工具收到共享取消信号，排队中的调用返回取消结果。

## Broker 文件工具、OutputStore 与 Host MCP

- **文件工具**（`virgo.tools.fs` + `virgo.file_access`）直接在 Broker 进程内执行 `PermissionPolicy`。读取已校验父目录下的条目时，Broker 可使用 `O_NOFOLLOW` 打开文件。如果条目是符号链接或平台缺少该标志，Broker 会先解析目标并校验目标的读取权限。写入通过临时文件原子替换（见[决策 002](../decisions/002-execution-boundaries-and-broker-tools.md)）。
  - 同一批模型工具调用中，两个 Broker 文件操作访问同一路径或有包含关系的目录树时，只要其中之一写入，就按提交顺序执行。No-Limit 模式下，`write` 或 `edit` 通过文件符号链接写入时，链接所在的路径和解析后的目标路径都参与排序。受限模式会拒绝写入末级符号链接。相互独立的路径操作和纯读取批次可以并行。文件工具直接在回执中报告无效路径和操作系统访问错误。权限策略拒绝访问时，回执带有 `resource_denied` 状态。
  - `read(path, offset, limit)` 从 1 开始编号，返回 `line|text`。超过 4,000 字符的行显示前缀及省略的字符数。每页最多 2,000 行。`tail=true` 读取尾部，与 `offset` 互斥。超过 10 MiB 的文件使用无行号的尾部预览。读取 PNG、JPEG、GIF 或 WebP 时只传 `path`，校验文件头后返回整张图像，上限为 5 MiB。
  - `write(path, content)` 写入整个文件。`edit(path, old_string, new_string, replace_all?)` 对至多 20 MiB 的 UTF-8 文件执行精确文本替换，并保留 UTF-8 BOM 及 LF/CRLF 行尾。除非设置 `replace_all=true`，否则 `old_string` 必须唯一匹配。`new_string` 为空时删除匹配文本。未找到匹配、匹配不唯一或结果无变化时会在替换文件前失败。同一条模型回复中针对同一文件的多个 `edit` 调用按提交顺序执行。
  - 只查文件的 `glob` 和搜索目录的 `grep` 在系统存在 `rg` 且目标目录下没有禁止读取的根路径时使用 `rg`。`rg` 不可用或报告搜索错误时回退到进程内的 Python 实现。`glob(type="directories")` 或 `type="all"`、直接在单个文件上搜索以及目录内有禁止读取路径时，均直接使用 Python。目录搜索默认遵守忽略规则。`include_ignored=true` 纳入被忽略的条目，仍排除 `.git`。
  - `glob` 按修改时间从新到旧排序，返回最多 `limit` 项（默认 200，上限 2,000）。`grep` 支持 `content`、`files` 和 `count` 模式。`offset` 为跳过的结果数（默认 0），`limit` 为返回上限（默认 100，最多 1,000）。内容模式的匹配行格式为 `path:line:excerpt`，最多可附带 100 行上下文（`path-line-excerpt`）。长行显示匹配处附近最多 500 个字符。`fixed_strings`、`ignore_case` 和 `multiline` 控制匹配方式。
- **输出存储。** Shell 输出通过管道传给 Broker。`OutputStore` 将短小的前台输出保留在内存中，持久化会话需要落盘的输出存入 `<session-dir>/outputs/`。`read_output` 在调用方的存储中解析不透明 ID，已保存的记录可在恢复会话后继续读取。
- **MCP 服务器**在主会话与子 Agent 间共享连接。Virgo 通过 `HostContext.unrestricted` 和 `SandboxExecutor` 启动 stdio 服务器；URL 端点由 Host 客户端连接。两类端点均执行项目信任校验与配置指纹绑定的工具授权（见 [MCP 配置](../guides/extensions.md#mcpmcp)）。
- 每个 POSIX Host 命令拥有独立的进程组（`HostProcess`）；Windows Host 命令运行在关闭即终止的 Job Object（`WindowsProcess`）中。

## 读取已保存的输出

`read_output` 读取已保存记录的快照，以 LF 分行。`offset` 从 1 开始，默认为 1；`limit` 默认为 200 行，最多 2,000 行。每页最多 50 KiB 和 2,000 个显示行。若结果给出 `next_offset`，可将它作为下一页的 `offset`。

| 查看目标 | 除 `output_id` 外的参数 |
| --- | --- |
| 从第 30 行开始 | `offset=30, limit=10` |
| 最后十行 | `tail=true, limit=10` |
| 从第 30 行开始忽略大小写查找正则匹配 | `pattern="error", ignore_case=true, offset=30` |

普通行最多显示 4,000 个字符并标出省略字符数。模式搜索会检查整行，显示首次匹配附近的摘录。需要查看前后文时，可根据匹配行号读取普通行页。`tail` 与显式 `offset` 或 `pattern` 互斥，`ignore_case` 必须与 `pattern` 搭配。

客户端 `web_search` 返回含查询、后端、检索时间和结果列表的 JSON。客户端 `web_fetch(url)` 接受公开的 HTTP(S) URL。HTTP 直连会检查解析出的地址和重定向，限制下载及解码后的字节数，并通过 `tools/_web_page.py` 从 HTML 提取 Markdown。提取正文超过 32 KiB 时，回执包含 UTF-8 预览、`truncated=true` 和指向完整正文的 `output_id`，可用此 ID 按行读取或按模式搜索。序列化的网页和 MCP 结果也受公共工具输出预算约束。

另见：[架构概览](architecture.md) · [权限模式与审批](../guides/permissions.md) · [原生执行与性能验收](execution-acceptance.md) · [决策 002](../decisions/002-execution-boundaries-and-broker-tools.md)
