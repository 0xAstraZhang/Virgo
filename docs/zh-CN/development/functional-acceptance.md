# 功能验收测试

[文档中心](../README.md) · [需求目录](functional-requirements.md) · [English](../../en/development/functional-acceptance.md)

按要修改的行为查找对应测试。报告验收结果时，记录提交、命令、运行环境和结果。

| 测试文件与用例 | 检查的行为 |
| --- | --- |
| [CLI](../../../tests/cli/test_main.py)：`test_cli_loads_features_and_streams_json`；[控制台](../../../tests/cli/test_console.py)：`test_print_mode_json_lines_stay_whole_across_threads` | CLI 输出契约与完整并发 JSON 记录；TUI 行为由呈现专用套件覆盖 |
| [REPL](../../../tests/cli/test_repl.py)：`test_double_slash_input_is_steered_as_prompt_not_queued_as_command`；[权限模式](../../../tests/harness/test_permission_modes_e2e.py)：`test_direct_file_approval_persists_in_session_and_preserves_the_mode` | 输入路由，以及固定回答下的审批适配器替换 |
| [审批呈现](../../../tests/cli/test_approval_prompts.py)：`test_grants_precede_details_with_distinct_project`；[提示组装](../../../tests/harness/test_prompt.py)：`test_switching_ui_language_preserves_main_and_child_model_requests`、`test_response_language_follows_user_message_in_each_ui_locale` | 本地化审批提示、固定的英文工具声明，以及遵循用户输入的回答语言指引 |
| [澄清](../../../tests/features/test_ask_user.py)：`test_clarification_availability_tracks_the_attached_ui`、`test_aborted_question_has_no_answer` | 接入或断开交互界面时，工具可见性随之切换，系统提示词保持一致。取消提问时不记录回答 |
| [提供商流](../../../tests/ai/providers/test_streaming.py)：`test_anthropic_streaming_roundtrip`、`test_openai_streaming_roundtrip`；[提供商错误](../../../tests/ai/providers/test_error_diagnostics.py)：`test_network_failure_retains_original_cause` | 本地协议夹具下的流规范化与传输失败分类 |
| [偏好设置](../../../tests/harness/test_preferences.py)：`test_remote_custom_provider_cannot_borrow_openai_credentials`、`test_effort_choice_only_changes_effort` | 凭据身份边界与模型/强度选择行为 |
| [test_fs.py](../../../tests/tools/test_fs.py)：`test_file_tools_enforce_read_scope`、`test_glob_and_grep` | 实际读取/检索与显式作用域失败 |
| [test_fs.py](../../../tests/tools/test_fs.py)：`test_edit_unique_multi_and_errors` | 目标编辑与歧义匹配失败 |
| [输出存储](../../../tests/harness/test_output_store.py)：`test_read_output_survives_session_resume`、`test_read_output_search_tail_and_line_paging`；[执行验收](execution-acceptance.md) | 可恢复有界输出；命令生命周期由适用执行套件验证 |
| [test_search.py](../../../tests/features/test_search.py)：`test_modes_offer_exactly_one_search_path`、`test_started_native_search_is_not_replayed_or_downgraded` | 搜索能力选择及已启动工作的重放限制 |
| [test_web_capabilities.py](../../../tests/features/test_web_capabilities.py)：`test_combination_fallback_is_cached_and_no_duplicate_tools`、`test_native_fetch_started_disables_model_retry` | 组合能力回退及托管工作重放限制 |
| [test_fetch.py](../../../tests/features/test_fetch.py)：`test_shared_web_budget_spans_search_and_fetch_and_resets_on_user_request` | 共享 Web 调用上限及重置行为 |
| [网页工具超时](../../../tests/features/test_web_timeouts.py) | 保存的搜索超时在当前会话和新会话中生效。使用回环 HTTP 和虚拟时钟验证抓取的剩余预算、超时和取消。 |
| [test_fetch.py](../../../tests/features/test_fetch.py)：`test_fetch_result_reaches_model_and_persisted_history` | 内容获取与持久化 |
| [权限模式](../../../tests/harness/test_permission_modes_e2e.py)：`test_changed_arguments_cannot_consume_another_path_permission`、`test_deny_and_noninteractive_policy_prevent_escalation`；[扩展边界](../../../tests/harness/test_extensions_e2e.py)：`test_project_extensions_require_trust_outside_the_project` | Broker 准入、确认与项目信任；原生保证需单独主机套件 |
| [Shell 信任](../../../tests/harness/test_sandbox_e2e.py)：`test_untrusted_project_shell_is_stripped_in_no_limit_mode`；[网页工具信任](../../../tests/harness/test_guardrails.py)：`test_untrusted_project_cannot_hijack_web_api_key_env_or_backend` | 项目信任保护所选 Shell 可执行文件、网页工具后端和 API 密钥来源 |
| [test_guardrails.py](../../../tests/harness/test_guardrails.py)：`test_high_risk_approved_once_executes_and_second_call_prompts_again` | 单次高危操作确认及分派前拒绝 |
| [test_guardrails.py](../../../tests/harness/test_guardrails.py)：`test_sandbox_unavailable_offers_one_shot_no_limit_and_preserves_session_mode`、`test_execution_failed_never_offers_no_limit_fallback` | 显式单次回退、会话模式不变及执行失败后禁止回退；不证明原生隔离 |
| [test_loop.py](../../../tests/agent/test_loop.py)：`test_parallel_results_are_emitted_as_completed_but_history_keeps_call_order` · [文件与 Shell 的混合批次](../../../tests/features/test_file_call_order.py) · [MCP 调用排序](../../../tests/features/test_mcp_extension.py) | 前台 Shell 前后各八路并发读取、文件冲突、同服务读写顺序、完成事件与模型收到的结果顺序 |
| [test_loop.py](../../../tests/agent/test_loop.py)：`test_steering_is_delivered_before_next_model_call`、`test_follow_up_and_stop_hook_continue` | 请求边界上的转向及跟进 |
| [test_loop.py](../../../tests/agent/test_loop.py)：`test_abort_stops_streaming`、`test_parallel_interrupt_signals_workers_cancels_queue_and_joins` | 流及排队/活动并发调用的取消 |
| [test_loop.py](../../../tests/agent/test_loop.py) · `test_max_turns` | 助手轮次上限 |
| [test_recovery_lifecycle.py](../../../tests/harness/test_recovery_lifecycle.py)：`test_provider_retry_after_uses_existing_attempts_and_wait_budget` | 有界重试 |
| [扩展加载](../../../tests/harness/test_extensions_e2e.py)：`test_request_fallback_cannot_replay_started_hosted_work` | 扩展请求回退不能重放已经启动的失败托管工作；启动前仍可正常回退 |
| [子代理](../../../tests/features/test_subagent.py)：`test_subagent_reuse_survives_session_resume`；[后台工作](../../../tests/features/test_background.py)：`test_job_tools_cannot_borrow_another_conversations_resources`；[核心契约](../../../tests/harness/test_extensions_e2e.py)：`test_children_share_budget_permission_ceiling_and_cancellation` | 可隔离复用的子状态、任务归属及继承上限 |
| [等待子任务](../../../tests/features/test_agent_wait.py) · [子代理通信](../../../tests/features/test_agent_messages.py) | 前台回执、等待任一或全部子任务、消息交付给所属主代理 |
| [委派对话](../../../tests/features/test_delegated_dialogues.py) · [打印模式收尾](../../../tests/cli/test_delegated_completion.py) | 前台委派和交互进程输入期间的提问、取消后迟到的答复、子任务等待被打断或问题未获回答时的打印模式收尾 |
| [子代理历史](../../../tests/harness/test_subagent_history.py) | 压缩和会话恢复后找回原文和保留的工具输出，只读子代理也能查阅自身历史 |
| [工具契约](../../../tests/ai/providers/test_tool_contracts.py) | 内置工具参数说明及模型请求中的实际回执 |
| [Todos](../../../tests/features/test_todo.py)：`test_incomplete_todos_survive_compaction_and_resume`、`test_invalid_todos_leave_previous_state_intact` | 跨压缩/恢复的有效清单状态及被拒更新 |
| [会话](../../../tests/harness/test_session.py)：`test_session_persists_and_resumes`、`test_resume_modes_recover_torn_tail`；[恢复生命周期](../../../tests/harness/test_recovery_lifecycle.py)：`test_background_failure_targets_original_runtime_after_switch` | 持久恢复，以及 UI 切换会话后的异步归属 |
| [提示组装](../../../tests/harness/test_prompt.py)：`test_user_system_and_project_context_survive_for_their_roles`、`test_permission_switch_updates_requests_and_restores_the_original_prefix` | 适用指令及受权限影响的请求前缀 |
| [模型请求压缩](../../../tests/harness/test_requested_compaction.py) | 并行工具批次落盘后执行压缩，保留用户追加输入、清单状态与只读权限，并可恢复会话 |
| [自动压缩](../../../tests/harness/test_compaction.py) · `test_first_turn_auto_compaction`、`test_unknown_window_pruning_of_old_read_results` | 通过提供方调用和落盘检查点验证窗口比例阈值与显式 token 阈值，覆盖窗口未知的情况 |
| [压缩](../../../tests/harness/test_compaction.py)：`test_manual_compaction_keeps_recent_and_strips_thinking`、`test_cancelled_compaction_ends_run_without_retry`；[提供商恢复](../../../tests/harness/test_compaction_protocols.py)：`test_provider_overflow_recovery` | 结构/历史完整性、取消与协议超限恢复；不证明任意语义保留 |
| [技能](../../../tests/features/test_skills.py)：`test_skills_listed_and_forced`；[MCP](../../../tests/features/test_mcp_extension.py)：`test_mcp_extension_reports_unavailable_servers_without_stopping`、`test_mcp_each_large_block_uses_originating_subagent_store` | 指令选择、外部服务失败隔离与结果归属 |
| [test_observability.py](../../../tests/harness/test_observability.py)：`test_main_request_header_is_persisted_before_dispatch_on_change` | 分派前记录有效配置 |
| [test_observability.py](../../../tests/harness/test_observability.py)：`test_retry_usage_includes_failed_attempt_without_double_counting_final` | 重试用量计入一次；不证明账单对账 |
| [test_store_usage.py](../../../tests/harness/test_store_usage.py)：`test_total_usage_counts_only_new_entries_and_follows_branch_switches` | 分支用量汇总 |
| [诊断](../../../tests/harness/test_diagnostics.py)：`test_redaction_covers_credentials_payloads_urls_and_exception_override`、`test_log_write_failure_keeps_original_diagnostic_on_stderr` | 脱敏、持久化兜底及原故障保留 |
| [作用域访问](../../../tests/features/test_diagnostic_access.py)：`test_shared_accounting_store_does_not_grant_child_or_sibling_evidence`；[查询契约](../../../tests/harness/test_diagnostic_query_contract.py)：`test_renamed_query_reference_can_be_followed_by_the_model`、`test_unavailable_query_is_not_advertised` | 作用域限制，以及从运行时实际暴露且已声明工具中选择查询名称 |
| [恢复生命周期](../../../tests/harness/test_recovery_lifecycle.py)：`test_reported_fault_does_not_start_an_extra_model_turn`；[查询契约](../../../tests/harness/test_diagnostic_query_contract.py)：`test_pending_evidence_uses_the_declared_query_name`、`test_compaction_checkpoint_uses_the_declared_query_name` | 在既有边界投递，以及可用的新检查点引用 |
| [扩展加载](../../../tests/harness/test_extensions_e2e.py)：`test_no_extensions_skips_all_optional_imports_and_preserves_core`、`test_disabled_extension_ids_skip_import_and_preserve_core` | 全局及逐项开关在导入前生效，核心工具继续可用 |
| [扩展加载](../../../tests/harness/test_extensions_e2e.py)：`test_failed_extension_rolls_back_and_cleanup_continues`；[扩展诊断](../../../tests/harness/test_extension_diagnostics.py)：`test_extension_import_failure_is_saved_and_startup_continues` | 注册/加载失败隔离与核心持续可用 |
| [test_compaction.py](../../../tests/harness/test_compaction.py) · `test_auto_compaction_and_task_share_request_budget` | 任务和摘要共用模型调用上限 |

## 复现重点检查

使用锁定的开发环境与现有 pytest 入口：

```bash
uv sync --locked --dev
uv run --no-sync pytest -q tests/test_architecture_matrix.py
uv run --no-sync pytest -q tests/harness/test_compaction.py::test_auto_compaction_and_task_share_request_budget tests/harness/test_permission_modes_e2e.py::test_direct_file_approval_persists_in_session_and_preserves_the_mode tests/harness/test_diagnostic_query_contract.py
uv run --no-sync pytest -q tests/harness/test_diagnostics.py tests/harness/test_recovery_lifecycle.py tests/harness/test_harness_boundaries.py
```

根据所改行为从验收映射补选相关套件。原生保证遵循[执行验收](execution-acceptance.md)。
