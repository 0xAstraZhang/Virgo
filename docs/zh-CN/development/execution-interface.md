# 执行接口

[文档中心](../README.md) · [项目首页](../../../README.zh-CN.md) · [English](../../en/development/execution-interface.md)

执行层是分层组织的核心基础设施，由基础模块 `virgo._win32`、`virgo.execution_policy`、`virgo.execution_types`、`virgo.process`，彼此独立的执行叶子（`virgo.file_access`、`virgo.output_store`、`virgo.sandbox`）以及统一装配门面 `virgo.execution` 组成。会话负责选择 **Read-Only**、**Workspace-Edit** 或 **No-Limit**（`execution.mode`），并为发起任务捕获不可变的执行上下文（`HostContext` 或 `SandboxContext`）。子任务与延迟任务沿用该捕获上下文，而非读取当前活跃的 UI 会话状态。

Windows 后端使用 pywin32 查询系统资源并管理句柄。Virgo 负责授权与清理规则，在写入可继承的 DACL 时保留原始 ACL 条目。

后台或设置了 `yield_time` 的 Shell 调用可用 `interactive: true` 打开 UTF-8 输入管道。`job_input` 每次最多写入 4096 个 Unicode 码点，并以 UTF-8 编码。接收程序要求整行时请显式传入 `\n`，设置 `close_stdin: true` 可在写入后发送 EOF。工具检查来源运行时和本次输入的字符，包括发给数据库客户端的破坏性语句。在同一模式下新增沙箱授权后可以继续输入，运行中的进程仍使用启动时的权限。切换模式或撤销进程启动时具备的权限后，后续写入和 EOF 都会被拒绝。管道已满、写入失败或部分写入时立即返回错误。部分写入会报告已写入的字节数，并保持管道打开。该管道适用于接受重定向标准输入的程序。需要控制终端的全屏程序依赖 PTY。

前台和后台 Shell 均支持 `workdir`。相对目录按当前任务目录解析，仅对本次调用生效。命令检查和启动使用同一解析目录，仍沿用原工作区权限。显式指定的目录无效时，Shell 在进程启动前返回可修正的 `workdir` 错误。执行边界建立失败时，调度仍会停止并报告诊断。对于 Python 或 Node 的读取失败，只有诊断提供了读取该路径的证据，且实际进程策略明确禁止读取该路径时，才会给出受保护路径提示。

在 POSIX 上，Shell 按 `bash`、`zsh`、`sh`、`dash`、`pwsh` 的优先顺序，从已发现的解释器中自动选择。启用 Host 版本探测时，Virgo 通过 `pwsh -Version` 查询 PowerShell 7 的版本，通过 `$PSVersionTable.PSVersion` 查询 Windows PowerShell 的版本。关闭版本探测时，PowerShell 工具说明给出两种原生命令退出行为。支持 `$PSNativeCommandUseErrorActionPreference` 的引擎（7.4 起默认具备此能力）遇到原生命令失败会停止执行。其余引擎传递最后一次原生命令的退出码。Shell 合并标准输出与标准错误。非交互命令的标准输入直接返回 EOF。Bash 和 Zsh 以 `set -e -o pipefail` 执行。

启用后台任务时，Shell 可用 `yield_time` 指定启动后的等待秒数（0–60）。`yield_time` 与 `background=true` 只能选其一。等待期间结束的命令通过回执返回完成结果和退出状态。若等待先到期，原进程继续运行，Virgo 会在命令完成后发送一次通知。用户插话或子代理提问可提前结束启动等待。

`timeout` 指定命令在任一模式下的运行时限。省略时，前台调用和设置了 `yield_time` 的调用均限时 300 秒。只有显式指定 `background=true` 才没有默认运行时限。

`job_input` 写入或发送 EOF 后报告已发送的字节数和 `wait_ended`。默认 `yield_time=0` 立即返回 `snapshot`。正数等待最多 60 秒；如果从本次输入开始捕获到新输出，随后观察到字节数连续 100 毫秒不变，可提前返回 `output_quiet`。日志中已有的未读提示不会启动静默计时。进程稍后仍可继续输出。进程完成、取消等待、用户插话、同批启动或等待的子代理提问以及原定超时，均优先于静默返回，对应 `completed`、`cancelled`、`user_input`、`needs_reply` 和 `timeout`。

两类回执会顺序返回同一任务的输出。`output_id` 标识完整日志，`output_bytes` 是本次快照捕获的总字节数，左闭右开区间 `[output_start, output_end)` 对应实际显示的源字节。标题和续读提示也占用预览的 8 KiB 和 2,000 个显示行。任务完成后仍可能有未读输出。`truncated` 为真时，将同一个 `output_id` 和 `byte_offset=output_end` 传给 `read_output` 即可续读。下一次 `job_input` 的回执也从 `output_end` 开始。实时日志末尾不完整的 UTF-8 字符会在剩余字节到达后返回。`job_output` 独立查看日志末尾，在为标题预留空间后保留最新的完整字符。尾部预览发生裁剪时，回执给出实际显示的字节范围和完整日志 ID。

在 POSIX 系统上，`yes sample | head -n 1` 即使已经打印所需的一行，也可能返回退出码 141。Bash 回执会保留失败状态，并提示上游进程可能因为管道提前关闭而收到了 SIGPIPE。

## 策略与进程启动

- `virgo.execution_policy.PermissionPolicy` 是 Broker 文件工具与原生 Shell 沙箱共用的单一 deny-first 策略数据模型。核心策略定义（`ExecutionMode`、`DEFAULT_MODES`、`HOST_MODE`、`PermissionSnapshot`、`PROTECTED_NAMES = (".virgo",)`、`PRIVATE_HOME_RELATIVES`、`default_private_paths`、`default_deny_rules`、`filter_sandbox_environment`）作为纯叶子模块不导入 `virgo.sandbox`、`virgo.execution` 或 `virgo.harness`；平台默认模式探测（`is_windows_sandbox_supported()`、`default_execution_mode()`）与 `HostContext`/`SandboxContext`/`SandboxExecutor` 装配位于 `virgo.execution`。针对私有凭据路径的硬性读拒绝不可覆盖（`hard_denied`），而针对项目 `.virgo` 的可确认写拒绝可在用户明确授权后通过 `policy.grant(...)` 放行。
- `virgo.execution_types` 定义共享执行契约（`ExecutionContext`、`ProcessRequest`、`ProcessHandle`、`ExecutionUnavailable`、`ExecutionFailed`、`ExecutionCancelled`、`FileAccessDenied` 及环境辅助函数），`virgo.process` 提供 POSIX `HostProcess` 与 Windows `WindowsProcess` 托管原语，避免与 `virgo.execution` 或 `virgo.tools` 产生循环依赖。
- `SandboxExecutor.run_process(request, context, cancellation)` 是本地进程的统一启动入口。`ProcessRequest` 显式声明 `argv`、`cwd`、基础 `env`、经过校验的可选 `env_overrides` 与标准流。无限制上下文（包括 No-Limit Shell 与通过 `HostContext.unrestricted` 启动的 Host stdio MCP 服务器）直接在宿主执行，不探测原生沙箱后端。
- 原生 Shell 适配器将 `PermissionPolicy` 编译到各平台后端：
  - **Linux（`bubblewrap`）**：`--ro-bind / /` 宽只读宿主视图、遮蔽 `private_paths`、丢弃 Linux capabilities、`--info-fd` 启动确认，且不依赖 `libseccomp`。 启动器须返回完整的 JSON 对象，包含正整数子进程 PID。回执残缺、无效，或管道为空且未确认启动器拒绝执行时，系统报告执行结果未知、可能已产生影响，并禁止重放。
  - **macOS（Seatbelt）**：直接使用 `/usr/bin/sandbox-exec`（每个执行器仅探测一次）配合 `HostProcess` 进程组托管。
  - **原生 Windows（标准 AppContainer `windows-appcontainer`）**：支持 NTFS 与 ReFS Dev Drive、会话级单 SID 与单次 OS 传播的 `SetNamedSecurityInfoW` 可继承 ACE、自动为 `.venv` 底层 Python 与用户自有 `PATH` 工具链授予只读 ACE、对未获批 `.virgo` 调用 `protect_readonly_path()`、在祖先目录缺少 `S-1-15-2-1` 时映射会话内 `DefineDosDeviceW` 虚拟盘符、预写 JSON 崩溃恢复日志，以及直接 `CreateProcessW` + `WindowsProcess` 关闭即终止的 Job Object 托管。
- 启动确认、取消、进程树清理与禁止自动重放诊断均由这些后端实现负责。不可用的原生边界绝不会静默回退到 Host（交互式 Shell 会话可在载荷启动前向用户请求一次性的显式 No-Limit 回退）。载荷释放后的任何失败（`ExecutionFailed`）绝不会触发自动重放。

## 同一条模型回复中的工具调度

每次模型请求都记录准备完成后的工具名称和参数 schema。重试或回退时重新准备。Virgo 按产生该回复的请求分发工具调用，未知工具回执列出该次请求声明的名称。如果工具实现在批次准入前已卸载或被替换，Virgo 会在启动调用前返回不可用回执。通过预检后，整批沿用当时绑定的工具实现。

Virgo 按提交顺序预检调用，按工具实现及该次请求的 schema 校验参数，调用钩子修改参数后再次校验。通过预检的顺序工具或前置工具（如 Shell、`job_input`、`file_changes`、`ask_user` 和 `request_permissions`）等前面的调用完成后单独运行。工具返回后，后续调用即可开始。后台启动工具以返回启动回执为界。顺序调用在预检阶段被拒绝时，其前后的独立读取仍可并发。

在两个顺序调用之间，只要有空位，Virgo 就调度依赖已满足的调用。`AgentConfig.max_parallel` 默认为 8，限制同批同时运行的调用数。一次回复可以提交超过该上限的调用。文件冲突和对同一 MCP 服务的调用可能形成段内依赖。每项工具完成时 UI 即收到结果，下一次模型请求会按提交顺序一次收到整批结果。

普通工具报错后，后续调用继续执行。`request_permissions` 失败会跳过同一回复中的所有后续进程调用，即使中间隔有其他工具。取消时，正在运行的工具收到共享取消信号，排队中的调用返回取消结果。

## Broker 文件工具、OutputStore 与 Host MCP

- **文件工具**（`virgo.tools.fs` + `virgo.file_access`）直接在 Broker 进程内执行 `PermissionPolicy`。读取已校验父目录下的条目时，Broker 可使用 `O_NOFOLLOW` 打开文件。如果条目是符号链接或平台缺少该标志，Broker 会先解析目标并校验目标的读取权限。写入通过临时文件原子替换（见[决策 002](../decisions/002-execution-boundaries-and-broker-tools.md)）。
  - 同一批模型工具调用中，两个 Broker 文件操作访问同一路径或有包含关系的目录树时，只要其中之一写入，就按提交顺序执行。No-Limit 模式下，`write` 或 `edit` 通过文件符号链接写入时，链接所在的路径和解析后的目标路径都参与排序。受限模式会拒绝写入末级符号链接。相互独立的路径操作和纯读取批次可以并行。文件工具直接在回执中报告无效路径和操作系统访问错误。权限策略拒绝访问时，回执带有 `resource_denied` 状态。
  - `read` 每页最多返回 2,000 行文本，每行以从 1 开始的 `<行号>|` 为前缀。还有内容时会给出下一页的偏移量，总行数未知时显示文件字节数。扫描到文件末尾时才能得到总行数。正向扫描与尾部精确计数每次最多读取 64 KiB，并在各块之间检查取消信号。取消读取会返回错误并丢弃本页。使用 `tail=true` 读取超过 10 MiB 的文件时给出起始字节偏移。若末行无法放入本页，提示会给出文件尾部可读取的字节范围。对不超过 5 MiB 的 PNG、JPEG、GIF 和 WebP 图片，验证文件头和宽高后整图返回。图片读取会拒绝文本分页参数。若一行过长，按提示的 `byte_offset` 和 `byte_limit` 再次调用 `read`。文本的字节页默认为 50 KiB（51,200 字节），每页最多显示 2,000 行，并保留完整的 UTF-8 字符。如果首个字符超过 `byte_limit`，本页会返回该字符，还有内容时，`next_byte_offset` 指向该字符之后的字节。字节偏移等于非空文件大小时，回执报告已到末尾并给出文件大小。偏移越界时，错误回执同时给出请求偏移和实际大小。
  - `file_changes` 按顺序编辑、创建、移动和删除普通文件。单文件局部替换用 `edit`，整文件写入用 `write`。跨文件有序修改、独占创建、移动或删除用 `file_changes`。可以传入单个变更对象或 JSON 编码的变更列表，编辑字段别名在校验前统一处理。Broker 在首次写入前检查所有声明路径。移动要求源文件有读写权限、目标有写权限。独占创建和 POSIX 移动通过硬链接发布尚不存在的目标。跨卷移动会先在目标文件系统暂存副本，用硬链接发布后再移除源文件。如果文件系统拒绝创建硬链接，选择允许硬链接的目标位置，从回执中的索引继续。所有模式都拒绝路径末级的符号链接。失败原因和从 0 开始的 `failed_index` 排在已完成的回执之前。`edit` 的编辑项从 0 开始编号，源文件行号从 1 开始，支持不超过 20 MiB 的 UTF-8 文件。若已完成的编辑使用了归一化匹配，回执还会给出匹配方式和原文件的行号范围。每种操作都有独立的字段说明。已指定操作类型的参数缺失或无效时，工具会在写入前指出具体字段。
  - 移动目标已存在时，选用空闲名称，从 `retry_from_index` 重试。预检失败时该索引为 0。如果移动已发布目标，却在移除源文件前失败，回执会在 `partial_move` 中列出两个路径，以及 `destination_published: true` 和 `source_removed: false`。`unexecuted` 只统计后续操作。检查两个路径并比较内容，决定应保留哪些版本。处理完这次移动后，如有剩余操作，从 `failed_index + 1` 继续。部分移动的回执会省略 `retry_from_index`。
  - `edit` 在替换前会将文件标识、大小和时间戳与读取时的记录比较。发现记录不符或文件消失时，编辑会停止，重试前应重新读取文件。识别原地写入还取决于文件系统的时间戳精度。在 Windows 上，编辑和跨卷移动会重新打开路径末级条目以读取元数据，打开时不跟随重解析点。工具对原始读取句柄和新句柄都使用 `fstat` 查询卷号、文件号、大小和时间戳。CPython 通过句柄和路径查询同一文件时，返回的变更时间可能不同。[CPython 的 Windows 时间戳行为](https://github.com/python/cpython/issues/157671)
  - 原生 Windows 的同卷移动只调用一次 `os.rename`，要求目标路径空闲。如果打开源文件的句柄禁止共享删除，重命名会在创建目标前失败。关闭句柄后可重试该项。只读文件成功移动后保留只读属性。如果其他程序恰好在重命名前替换了源文件，Virgo 会移动当时位于源路径的文件。[Python 重命名语义](https://docs.python.org/3/library/os.html#os.rename)
  - 在 Linux 和 macOS 上，同一文件系统内的移动先在目标创建硬链接，移除源文件前会确认两个名字仍指向同一文件。所有平台的跨卷移动都会在移除源文件前确认它仍与复制时的版本一致。编辑及这两种移动的最终检查与替换或删除是两次独立调用，其他程序在两者之间保存仍可能发生冲突。
  - `edit` 的每项替换都必须提供 `old_text` 和 `new_text`。在同一次调用中混用顶层替换字段与 `edits` 数组会在写入前被拒绝。全为空白字符的 `old_text` 必须按原文精确匹配。成功时，回执报告实际更改的源文件行号和换行符净增减数。若匹配片段已等于替换文本，该片段仍参与重叠检查。回执列出编辑索引、匹配方式、无变更匹配数及首个匹配的源行号。编辑结果与原文完全相同时，工具返回无变更错误并跳过写入。默认的 `replace_all=false` 会统计全部候选匹配，包括相互重叠的匹配，并仅保留前五处位置用于歧义回执。`replace_all=true` 按不重叠的匹配进行替换。使用归一化匹配时，回执会给出匹配方式和原文件的行号范围。若整行宽松匹配在读到 `old_text` 要求的最后一个换行符之前已到达文件末尾，回执会注明原文缺少该换行符。将 `new_text` 设为空字符串会删除匹配片段。匹配范围外的字节原样保留。替换文本中的新行沿用首个受影响行的换行符。若文件末行没有换行符，则沿用前一个换行符。
  - `glob` 和 `grep` 默认通过受权限策略约束的 Python 匹配器遵守 `.gitignore`。设为 `include_ignored=true` 可包含被忽略的条目。目录遍历始终跳过名为 `.git` 的条目，包括链接工作树根目录的 `.git` 文件。`glob` 模式中的 `**` 匹配各层级的条目，包括搜索目录的直属条目。末尾的斜杠不筛选目录。查找子目录中的内容用 `sub/**`，查找目录本身用 `sub/` 并设 `type="directories"`。目录中符合遍历条件的文件超过 10 万个或有目录无法列举时，两者都会提示搜索不完整。回执保留已找到的结果，并给出无法扫描的目录数。
  - `grep` 的 `content`、`files` 和 `count` 三种模式默认逐行匹配 Unicode 文本。每页默认 100 项，最多可请求 10,000 项。content 模式按匹配行计数，其余模式按文件计数。结果行共用 2 MiB 预算。使用游标续页时可以省略 `offset` 或传入零。单行搜索按块读取超过 64 KiB 的文件。当块内的字节足以排除字面量匹配时，仅保留上下文需要的行，跳过其余行的逐行匹配。`multiline=true` 开启跨行匹配，`fixed_strings=true` 按字面量匹配。一般正则表达式沿用 Python `re` 的匹配语义。匹配进程会在长扫描中报告进度。匹配期间连续 0.5 秒没有结果或进度时，工具会终止搜索并返回错误。可简化表达式，或用 `fixed_strings=true` 查找字面文本。取消进行中的匹配会结束搜索并丢弃本页。目录搜索保留匹配结果，并按页报告跳过的二进制文件、超过 5 MiB 的文件和不可读条目的数量及示例路径。遇到 FIFO 或指向未授权目标的文件符号链接时，跳过示例显示遍历到的条目路径。显式指定的目标仍须通过读取权限检查。直接搜索特殊文件、二进制文件或超限文件会返回错误。
- **命令输出**（`virgo.output_store.OutputStore`）通过管道回传 Broker，按会话持久化在 `<session-dir>/outputs` 下，使用紧凑的 16 字符 ID（`out_<12-hex>`，兼容旧版 48 位十六进制 ID），通过 `read_output` 提供模式搜索、尾部读取、按行分页与 UTF-8 字符边界对齐的字节分页，支持会话回收清理。较短的前台输出保留在内存中。前台输出转存或关闭落盘文件失败时，Shell 会在清理进程后报告捕获错误，并丢弃不完整的记录。
- **MCP 服务器**在主会话与子 Agent 间共享连接。Virgo 通过 `HostContext.unrestricted` 和 `SandboxExecutor` 启动 stdio 服务器；URL 端点由 Host 客户端连接。两类端点均执行项目信任校验与配置指纹绑定的工具授权（见 [MCP 配置](../guides/extensions.md#mcpmcp)）。
- 每个 POSIX Host 命令拥有独立的进程组（`HostProcess`）；Windows Host 命令运行在关闭即终止的 Job Object（`WindowsProcess`）中。

`glob` 按修改时间对候选结果排序，返回单页列表，目录名带尾斜杠。`grep` 每页最多 10,000 条结果，最多 100 行上下文。匹配行和上下文行显示约 500 字符的摘录。跳过文件时会列出示例路径。

## 读取已保存的输出

客户端 `web_fetch` 将连续的 gzip 成员解压后拼成一个响应正文，也支持带 zlib 封装和无封装的 deflate。一个 HTTP 分块可以在压缩头部中间结束，也可以跨越多个 gzip 成员。`fetch.maxBytes` 分别限制整个响应的编码字节数和解压后的字节数。压缩数据损坏或不完整（包括最后一个 gzip 成员被截断）时，抓取会报错。

HTTP 直连取得 HTML 后，生成的 Markdown 保留 `main` 或 `article` 内的页眉，省略导航菜单及其嵌套菜单。没有 `href` 属性的锚点保留为可见文本。

`web_fetch` 对无效 URL、网络错误和 HTTP 错误也返回 JSON 错误。

客户端 `web_fetch` 的 HTTP 和 DeepSeek 成功结果均为完整的 JSON 对象，最多占 51,200 个 UTF-8 字节和 2,000 行。提取的正文预览最多 32 KiB，并可根据序列化后回执的大小进一步缩短。预览缩短时，`output_id` 指向完整的提取正文，`next_offset` 是预览结束处的 UTF-8 字节偏移。回执也给出提取正文的字符数和 UTF-8 字节数。将 `next_offset` 作为 `read_output` 的 `byte_offset` 即可续读。标题因回执预算缩短时会设置 `title_truncated`。耗时较长时，回执可在同一个 JSON 对象中包含 `duration_seconds`。URL 字段无法放入最小回执时，工具会返回有界的 JSON 错误，内含正文 ID 和 `next_offset=0`。

网页已取回但完整正文保存失败时，`web_fetch` 返回说明本地存储失败的 JSON 错误，省略输出 ID 和续读偏移，也不会再次抓取该页。

客户端 `web_search` 接受非空白查询，DuckDuckGo 最多 2,000 个字符，DeepSeek 最多 128 个字符。结果条数 `limit` 可设为 1 至 10。成功回执是完整的 JSON 对象，最多占 51,200 个 UTF-8 字节和 2,000 行。结果超出预算时，`results` 按原顺序展示完整条目，`shown_count` 是实际展示条数，`total_count` 是本次检索取得的条数，`truncated` 为 true。要读取全部条目及其搜索元数据，将顶层 `output_id` 传给 `read_output`，从 `byte_offset=0` 开始，之后按每页的 `next_offset` 续读。

前台 Shell 调用可用 `preview_kib`（1–50 KiB，默认 50）选择首屏大小。后台和设置 `yield_time` 的调用接受显式默认值，并使用各自的回执大小限制。前台进程清理失败时会保留输出记录，包括零字节记录。回执分别报告清理失败与预览截断状态。预览缩短时会附上完整输出的 `output_id`。在同一个 ID 上，`read_output` 支持以下读取方式。

| 想查看的内容 | 除 `output_id` 之外的参数 |
|---|---|
| 命中行及前后文 | `pattern="ERROR", fixed_strings=true, context=2` |
| 指定区间的带行号正文 | `line_offset=30, line_limit=10` |
| 最后十行 | `tail=true, line_limit=10` |
| 指定字节范围 | `byte_offset=0, byte_limit=4096` |

单独传入 `tail=true` 会返回字节范围头和无行号正文。加上 `line_limit` 后，快照不超过 64 MiB 时返回带行号的行尾。保存的日志按 LF 分行。源文件工具（`read`、`grep`、`edit`）按 Unicode 换行符分行。

每个字节页的首行给出从 0 开始的实际范围 `[offset, end_offset)`、总字节数和 `next_offset`。下一页的 `byte_offset` 取返回的游标。即使受显示上限影响，游标也只跨过本页实际展示的源字节。例如，从 `AB界CD` 的开头读四个字节，返回正文 `AB` 和 `next_offset=2`。游标为 null 表示已到末尾。日志仍在增长时，将 `end_offset` 作为下次的 `byte_offset` 即可查看新增内容。字节读取会区分空输出、当前输出末尾和请求偏移越界。若字节尾页太小，连最后一个 UTF-8 字符都无法显示，它会返回该字符的完整内容。

按行分页、尾读和搜索都按 LF 计算日志行号。进度输出中的单独回车仍属于同一源行。按行读取和模式搜索都以打开日志时的大小为界。`line_offset` 越界时，错误回执给出请求的行号和该快照的行数。尾页未编号且末行被截短或页面太小无法显示时，按提示在同一 `output_id` 上单独使用 `tail=true` 即可读取末尾字节。按行分页时用返回的 `line_offset` 续读。单行超出按行读取上限时，用提示中该行的 `byte_offset` 切换为字节分页。

文件搜索和已保存输出的搜索会展示长行中首次命中位置附近的文本。`grep.limit` 在 `content` 模式按不同的匹配源文件行计数，在 `files` 和 `count` 模式按匹配文件计数，默认 100。`content` 模式对跨行匹配覆盖的每一行各计一次。`count` 模式的文件内计数在单行搜索时按匹配行计算，在多行搜索时按匹配次数计算。结果、上下文和分隔符共用每页 2 MiB 预算。确认还有匹配时，将页首的 `cursor` 原样传入相同的搜索。工具沿当前可读的目录列表找到分页位置，从该文件继续匹配。如果查询或边界条目已改变，工具会提示游标失效。各页读取文件的当前内容。也可使用数字 `offset` 从头扫描并跳过匹配。如果该页有内容已保存，先用 `read_output` 按字节读完这一页，再继续搜索。目标路径不存在时返回错误。

搜索已保存的日志时，每个匹配的 LF 源行计一次。搜索与 `grep` 共用受限正则匹配机制。匹配期间连续 0.5 秒未返回结果或进度时，工具会报告超时。取消搜索会丢弃本页。未传 `pattern` 时可显式使用搜索选项的默认值 `fixed_strings=false`、`ignore_case=false`、`context=0` 和 `max_matches=100`。含回车的进度行可能占用多个显示行，每页最多显示 2,000 行。命中摘录、上下文、分组分隔符和续读提示共用页面预算。若提示上下文已省略，可按行号读取命中附近的正文。继续搜索时，在同一输出 ID 和模式上使用页中显示的 `line_offset`。

极小页面的恢复提示可能超过请求的正文大小。若连命中的开头都放不下，回执会给出匹配行号和该行的起始字节偏移。已保存输出的模式搜索在遇到超过 1 MiB 的行时暂停。回执给出尚未搜索的字节范围，可按字节读取；若后面还有内容，同时给出下一行的偏移量。

另见：[架构概览](architecture.md) · [权限模式与审批](../guides/permissions.md) · [原生执行与性能验收](execution-acceptance.md) · [决策 002](../decisions/002-execution-boundaries-and-broker-tools.md)
