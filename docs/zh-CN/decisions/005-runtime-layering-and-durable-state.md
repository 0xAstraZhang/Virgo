# 005 — 运行时分层、扩展机制边界与本地持久化存储

[决策索引](README.md) · [文档中心](../README.md) · [English](../../en/decisions/005-runtime-layering-and-durable-state.md)

**状态：** 已落地

## 背景

会话负责运行模型对话、管理跨轮次的任务，并为多种界面提供服务。会话历史、已保存输出、授权和诊断各有不同的归属与恢复要求。

## 决策

- **包边界。** CLI、扩展和会话装配等上层依赖底层的 AI、代理和执行组件。`tests/test_architecture_matrix.py` 检查包和模块的导入。`AgentSession` 组装服务，扩展通过 `ExtensionAPI` 注册能力。
- **核心工具。** 会话装配文件操作、已保存输出读取、`compact_context`、Shell 与权限请求。可用工具取决于运行时角色和已启用的能力。
- **可选扩展。** Virgo 内置 `skills`、`ask_user`、`subagent`、`background`、`web`、`mcp` 和 `todo`。前五个 ID 使用内置实现。对于 `mcp`、`todo` 和自定义 ID，优先采用受信任项目文件，其次是用户文件，最后是内置实现。加载器在导入前检查 `extensions.<id>.enabled`，`--no-extensions` 跳过所有可选来源。配置服务器后，MCP 才会加载 SDK。
- 会话语言属于呈现层。Virgo 发给模型的指令、内置工具声明和回执使用英文，使切换界面语言前后的请求内容保持一致。用户输入、文件内容和外部工具数据保留原文。
- **Core 统一托管后台任务**：`AgentSession`（组合 `ToolRegistry` 与 `ModelRegistry`）与 `JobManager` 负责会话存储、生命周期通知和进程/任务清理。`Runtime` 执行对话，`background` 和 `subagent` 扩展通过 `ExtensionAPI` 注册相应的模型工具和用户命令。
- **按职责拆分的故障隔离持久化存储**：
  - **会话树（`sessions/<workspace-slug>/<timestamp>_<id>/session.jsonl`）**：带文件锁的追加写入 JSONL 树，可写恢复时自动截断末尾未换行的不完整记录；持久化异常时 fail-closed 抛出 `SessionSaveError` 且不丢弃内存历史。追加写入时会在写锁内验证未换行的末条记录。如果记录不完整，本次保存失败，可通过可写恢复修复日志。
  - **已保存输出（`<session-dir>/outputs/`）。** Broker 管理输出文件和注册表。持久化会话恢复后，可用不透明的 `out_<12-hex>` ID 读取已保存的输出。`read_output` 支持带行号的分页、尾读和正则搜索。短小的前台命令输出保留在内存中。
  - **子代理轨迹（`<session-dir>/subagents/`）。** `SubagentStore` 为每个可复用的 `agent_id` 保存独立日志，记录其模型和只读设置。子代理日志与父对话记录分开存储，生命周期随所属会话。前台运行直接返回结果，后台的 `job_id` 标识当前任务管理器中的一次运行。
  - **诊断（`logs/diagnostics.sqlite3`）。** `DiagnosticLog` 在独立于会话存储的 WAL 模式 SQLite 数据库中持久化错误记录。用户可以通过 `/diagnostics` 浏览记录或按 ID 查看错误。
  - **持久授权（`permission-grants.sqlite3`）**：单一 `resource_grants` 表，按 `(project, mode, resource, target)` 存储。

## 取舍与约束

- **重型可选依赖必须延迟导入**：内置扩展和可选功能在未配置时不得拖累冷启动预算。
- **禁止反向依赖 `harness` 或 `cli`**：核心策略、执行层、沙箱和 Agent 模块必须无需构造 TUI 或完整 `AgentSession` 即可独立测试。
- **隔离故障域**：诊断日志写入失败绝不能破坏会话保存，单个扩展初始化失败必须干净回滚而不导致启动崩溃。

## 相关文档

- [架构概览](../development/architecture.md)
- [扩展](../guides/extensions.md)
- [执行接口](../development/execution-interface.md)
