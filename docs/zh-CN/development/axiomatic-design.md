# 设计选择如何影响功能

[文档中心](../README.md) · [架构概览](architecture.md) · [English](../../en/development/axiomatic-design.md)

任务和摘要共用模型调用次数。假设一次任务最多能调用模型两次：如果第一轮后需要生成摘要，第二次调用就会用于摘要，任务只能停在这里。这个例子说明了设计分析要回答的问题：改动一个设置时，哪些功能会跟着变？哪些结果应该保持一致？

## 需求、实现和约束

用户需要一个轻量、可扩展的终端助手，可以在支持的平台上查看和修改代码、运行命令，并在之后继续工作（CA0）。Virgo 的总体目标（FR0）是在用户授权和资源上限内协作完成任务，保存继续工作所需的状态。为此，`AgentSession` 把各层组件组装起来，让模型和工具配合工作（DP0）。

功能需求（FR）描述用户或调用方能观察到的结果。例如，重新打开会话后能继续之前的对话。设计选择（DP）描述实现办法。对于会话恢复，Virgo 把历史按树组织，写入加锁的 JSONL 文件，每次追加新记录。[需求目录](functional-requirements.md)按八个主题列出 43 项具体结果、对应的实现和验收条件。编号跟随功能，即使实现从核心移到扩展，也能用原编号查找。

## 实现要遵守哪些限制？

- **C1 防止误操作。** 执行护栏针对模型偶尔做错的操作。恶意代码、蓄意绕过和提示注入攻击链超出了它的防护范围。[护栏威胁模型](../decisions/001-guardrail-threat-model.md)
- **C2 响应时间。** 在一级支持主机上，冷启动到首条 Shell 命令完成的目标是 5 秒以内，重复执行短命令是 2 秒以内，Broker 读取是 250 毫秒以内。后两项的开销应与仓库大小无关。未配置的可选 SDK 在冷启动时无需导入。[执行验收](execution-acceptance.md)
- **C3 平台。** 支持 Linux、macOS、普通用户权限下受支持的 Windows 11，以及 Windows + WSL2，使用 Python 3.11 或更高版本。原生隔离要在对应主机上验证。[原生沙箱](../decisions/003-native-sandbox-backends.md)
- **C4 工作量。** 模型请求和助手轮次受配置上限约束。共用模型或 Web 调用额度的操作都要计入同一上限。

更换实现时，以下行为仍须成立：

- **I1 执行失败时。** 原生隔离不可用时，Virgo 阻止执行。用户可以交互式地选择仅此次使用 No-Limit，会话仍保留原模式。命令只要可能已经启动，Virgo 就不会自动重跑。[执行边界](../decisions/002-execution-boundaries-and-broker-tools.md)
- **I2 保存失败时。** 扩展加载、诊断报告或界面显示失败时，原操作的结果和会话状态都应保留。如果会话历史本身保存失败，Virgo 必须停止后续工作。[会话持久化](../decisions/005-runtime-layering-and-durable-state.md)

**I3 缓存。** 当前策略在普通轮次追加历史，两次压缩之间保持系统指令和已保留的内容不变。将来可以更换策略，只要仍兼顾延迟、成本和对话连续性。[上下文压缩](../decisions/006-three-layer-provider-agnostic-compaction.md)

## 怎样判断两个功能会不会互相影响？

先看代码结构。[架构测试](../../../tests/test_architecture_matrix.py)读取源码中的 `import` 和 `from … import`，包括函数内部和 `TYPE_CHECKING` 中的导入。它检查循环依赖、分层方向、指定同级组件之间的导入和部分跨层接口的用法。运行时还可以[动态加载扩展](../../../src/virgo/harness/extensions.py)、调用回调、修改共享状态或消耗同一份预算，这些关系要另外检查。

再看实际行为。固定任务和输入，改变一项设置、替换一个组件或模拟一次故障，观察另一项功能的结果。下表用需求目录的编号指向具体实现和结果。[功能验收](functional-acceptance.md)列出了每个场景的条件和测试入口。

### 按设计应当发生的变化

| 改动的实现 | 观察的功能 | 测试检查的结果 | 对应用例 |
| --- | --- | --- | --- |
| DP-E.4 | FR-E.1 | 固定低压缩阈值，改变调用上限影响下一次普通请求能否分派。 | `test_auto_compaction_and_task_share_request_budget` |
| DP-F.4 | FR-E.1 | 固定调用上限为 2，改变压缩阈值影响剩余调用用于任务还是摘要。 | `test_auto_compaction_and_task_share_request_budget` |
| DP-E.4 | FR-F.4 | 固定需要摘要的条件，改变调用上限影响是否生成摘要检查点。 | `test_auto_compaction_and_task_share_request_budget` |
| DP-F.1 | FR-E.1 | 注入权威历史写入失败，阻止后续请求并保留未保存历史（故障场景）。 | `test_failed_save_stops_requests_and_keeps_history` |
| DP-D.1 | FR-F.3 | 切换并恢复权限模式时，同一请求上下文中的写入边界随之变化。 | `test_permission_switch_updates_requests_and_restores_the_original_prefix` |
| DP-D.6 | FR-H.1 | 同一项目扩展仅在外部显式选择信任时执行。 | `test_project_extensions_require_trust_outside_the_project` |

### 在测试条件下应保持一致的结果

| 改动的实现 | 观察的功能 | 测试检查的结果 | 对应用例 |
| --- | --- | --- | --- |
| DP-A.4 | FR-D.3 | 在相同工作区、策略、请求和回答下换用终端输入，文件审批结果相同。 | `test_direct_file_approval_persists_in_session_and_preserves_the_mode` |
| DP-H.1 | FR-G.5 | 替换已注册且声明的诊断查询工具名称，新引用仍可正确使用。 | `test_renamed_query_reference_can_be_followed_by_the_model` |
| DP-H.1 | FR-G.6 | 替换已声明查询工具名称，待投递及检查点引用使用新名称。 | `test_pending_evidence_uses_the_declared_query_name`、`test_compaction_checkpoint_uses_the_declared_query_name` |
| DP-H.1 | FR-G.4 | 禁用查询扩展，诊断日志仍然可用。 | `test_model_diagnostics_feature_can_be_disabled_without_disabling_logs` |
| DP-A.1 | FR-G.4 | 注入诊断 UI 打印失败，已持久化原错误的身份和去重保持有效。 | `test_failing_ui_does_not_destroy_original_error_or_recurse` |

这六项已知影响可以按先后顺序排列。例如，先确定调用上限，再看摘要能否生成，最后看任务能否继续。已知关系没有形成循环。把“任务”和“摘要”各自笼统看成一项功能，就容易忽略它们共用调用额度这个原因。没有测试过的组合仍然未知。

## 设计公理在这里回答什么问题？

**独立公理**问的是，调整一项设计时，还要跟着调整什么？如果每个选择只影响自己的需求，就可以分别调整。如果有单向影响，可以先定上游，再调下游。现有测试只覆盖部分组合。评审改动时，应先确认观察到的影响是否必要。例如，任务和摘要必须合计用量，项目扩展必须经过信任确认，结果必须关联到来源，会话保存失败必须停止后续请求。

**信息公理**问的是，在规定条件下，所有要求同时满足的概率有多大？这个概率越高，设计的信息量越低。要用各项成功率相乘来估算整体成功率，需要先证明这些结果相互独立。现有测试检查特定输入下的结果。要估算真实任务的整体成功率，还需要相应的任务样本和测量。

[MIT 公理设计研究组定义](https://web.mit.edu/axiom/www/introduction.shtml)、[Suh 的公理设计导论](https://web.mit.edu/2.882/www/chapter1/chapter1.htm)、[MIT 关于叶级分解与重排的研究](https://web.mit.edu/pccs/pub/2003/melvin-manufacturing.pdf)。
