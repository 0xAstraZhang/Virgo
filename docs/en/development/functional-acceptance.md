# Functional acceptance tests

[Documentation](../README.md) · [Requirements](functional-requirements.md) · [简体中文](../../zh-CN/development/functional-acceptance.md)

Use the table to find tests for the behavior you are changing. Record the commit, command, host environment, and result when reporting a run.

| Test file and examples | Behavior checked |
| --- | --- |
| [CLI](../../../tests/cli/test_main.py): `test_cli_loads_features_and_streams_json`; [console](../../../tests/cli/test_console.py): `test_print_mode_json_lines_stay_whole_across_threads` | CLI output contracts and complete concurrent JSON records; presentation-specific suites cover TUI behavior |
| [REPL](../../../tests/cli/test_repl.py): `test_double_slash_input_is_steered_as_prompt_not_queued_as_command`; [permission modes](../../../tests/harness/test_permission_modes_e2e.py): `test_direct_file_approval_persists_in_session_and_preserves_the_mode` | Input routing and fixed-answer approval adapter substitution |
| [Approval presentation](../../../tests/cli/test_approval_prompts.py): `test_grants_precede_details_with_distinct_project`; [prompt assembly](../../../tests/harness/test_prompt.py): `test_switching_ui_language_preserves_main_and_child_model_requests`, `test_response_language_follows_user_message_in_each_ui_locale` | Localized approvals, stable English tool declarations, and user-directed reply language |
| [Interactive questions](../../../tests/features/test_ask_user.py) | The main agent waits for a selection or typed answer. The UI offers a custom choice, and unattended timeout and cancellation record no answer. |
| [Provider streaming](../../../tests/ai/providers/test_streaming.py): `test_anthropic_streaming_roundtrip`, `test_openai_streaming_roundtrip`; [provider errors](../../../tests/ai/providers/test_error_diagnostics.py): `test_network_failure_retains_original_cause` | Stream normalization and classified transport failures on local protocol fixtures |
| [Preferences](../../../tests/harness/test_preferences.py): `test_remote_custom_provider_cannot_borrow_openai_credentials`, `test_effort_choice_only_changes_effort` | Credential identity boundaries and model/effort selection behavior |
| [File reads](../../../tests/tools/test_fs.py) · [Search backends](../../../tests/tools/test_search.py) | File access scope, equivalent `rg` and Python results on the test tree, and Python fallback for nested read denies or unsupported regexes. |
| [Hashline editing](../../../tests/tools/test_hashline_edit.py) · [Search anchors](../../../tests/tools/test_search.py) | Anchors from reads and search hits work on wide lines. Batch edits use the original snapshot. Stale and overlapping anchors leave the file intact. |
| [Output paging](../../../tests/harness/test_output_paging.py) · [Output storage](../../../tests/harness/test_output_store.py) | Provider-visible 1-based line pages, LF boundaries, inline truncation, regex matches, tail reads and saved IDs across session resume. |
| [Shell results](../../../tests/tools/test_bash.py) · [Background jobs](../../../tests/features/test_background.py) | Foreground failures and background notifications carry structured hints when the effective sandbox policy matches the error. |
| [test_search.py](../../../tests/features/test_search.py): `test_modes_offer_exactly_one_search_path`, `test_started_native_search_is_not_replayed_or_downgraded` | Search capability selection and started-work replay guard |
| [test_web_capabilities.py](../../../tests/features/test_web_capabilities.py): `test_combination_fallback_is_cached_and_no_duplicate_tools`, `test_native_fetch_started_disables_model_retry` | Combined capability fallback and hosted-work replay guard |
| [test_fetch.py](../../../tests/features/test_fetch.py): `test_shared_web_budget_spans_search_and_fetch_and_resets_on_user_request` | Shared Web-call cap and reset behavior |
| [Web timeouts](../../../tests/features/test_web_timeouts.py) | Saved search timeouts in current and new sessions. Loopback HTTP and a virtual clock verify the remaining fetch budget, expiry and cancellation. |
| [Client fetch](../../../tests/features/test_fetch.py) · [HTTP extraction](../../../tests/features/test_fetch_http.py) | Model-visible `web_fetch` content and saved large bodies, checked HTTP connections and HTML-to-Markdown extraction. |
| [Permission modes](../../../tests/harness/test_permission_modes_e2e.py): `test_changed_arguments_cannot_consume_another_path_permission`, `test_deny_and_noninteractive_policy_prevent_escalation`; [extension boundaries](../../../tests/harness/test_extensions_e2e.py): `test_project_extensions_require_trust_outside_the_project` | Broker admission, confirmation and project trust; native guarantees require separate host suites |
| [Shell trust](../../../tests/harness/test_sandbox_e2e.py): `test_untrusted_project_shell_is_stripped_in_no_limit_mode`; [web trust](../../../tests/harness/test_guardrails.py): `test_untrusted_project_cannot_hijack_web_api_key_env_or_backend` | Project trust protects the selected Shell executable and the web backends and API key sources |
| [test_guardrails.py](../../../tests/harness/test_guardrails.py): `test_high_risk_approved_once_executes_and_second_call_prompts_again` | One-time high-risk confirmation and refusal before dispatch |
| [test_guardrails.py](../../../tests/harness/test_guardrails.py): `test_sandbox_unavailable_offers_one_shot_no_limit_and_preserves_session_mode`, `test_execution_failed_never_offers_no_limit_fallback` | One-shot fallback, unchanged session mode and no fallback after execution failure; not native isolation |
| [test_loop.py](../../../tests/agent/test_loop.py): `test_parallel_results_are_emitted_as_completed_but_history_keeps_call_order` · [Mixed file and Shell batches](../../../tests/features/test_file_call_order.py) · [MCP ordering](../../../tests/features/test_mcp_extension.py) | Eight simultaneous reads on each side of a foreground Shell, file conflicts, per-server ordering, completion events and ordered model history |
| [test_loop.py](../../../tests/agent/test_loop.py): `test_steering_is_delivered_before_next_model_call`, `test_follow_up_and_stop_hook_continue` | Steering and follow-up at request boundaries |
| [test_loop.py](../../../tests/agent/test_loop.py): `test_abort_stops_streaming`, `test_parallel_interrupt_signals_workers_cancels_queue_and_joins` | Cancellation of streaming and queued/active parallel calls |
| [test_loop.py](../../../tests/agent/test_loop.py) · `test_max_turns` | Assistant turn limit |
| [test_recovery_lifecycle.py](../../../tests/harness/test_recovery_lifecycle.py): `test_provider_retry_after_uses_existing_attempts_and_wait_budget` | Bounded retries |
| [Extension loading](../../../tests/harness/test_extensions_e2e.py): `test_request_fallback_cannot_replay_started_hosted_work` | An extension requesting fallback cannot replay failed hosted work that has started; before-start fallback still works |
| [Subagents](../../../tests/features/test_subagent.py): `test_subagent_reuse_survives_session_resume`; [background work](../../../tests/features/test_background.py): `test_job_tools_cannot_borrow_another_conversations_resources`; [core contracts](../../../tests/harness/test_extensions_e2e.py): `test_children_share_budget_permission_ceiling_and_cancellation` | Isolated reusable child state, job ownership and inherited limits |
| [Delegated conversations](../../../tests/features/test_delegated_dialogues.py) · [Print completion](../../../tests/cli/test_delegated_completion.py) | Foreground answers, background child listing, waiting and reuse, cancellation, and delivery to the parent. |
| [Output recovery](../../../tests/harness/test_output_recovery.py) | L1 placeholders retain an output ID for shortened child answers, search results and MCP output. |
| [Built-in inventory](../../../tests/tools/test_builtin_contracts.py) · [Schema validation](../../../tests/ai/test_validate.py) · [Provider contracts](../../../tests/ai/providers/test_tool_contracts.py) | The default main registry has 18 tools. Built-in arguments undergo local validation. Extended schema keywords pass through and results reach provider requests. |
| [Todos](../../../tests/features/test_todo.py): `test_incomplete_todos_survive_compaction_and_resume`, `test_invalid_todos_leave_previous_state_intact` | Valid checklist state across compaction/resume and rejected updates |
| [Sessions](../../../tests/harness/test_session.py): `test_session_persists_and_resumes`, `test_resume_modes_recover_torn_tail`; [recovery lifecycle](../../../tests/harness/test_recovery_lifecycle.py): `test_background_failure_targets_original_runtime_after_switch` | Durable recovery and asynchronous ownership despite UI session switching |
| [Prompt assembly](../../../tests/harness/test_prompt.py): `test_user_system_and_project_context_survive_for_their_roles`, `test_permission_switch_updates_requests_and_restores_the_original_prefix` | Applicable instructions and permission-dependent request prefixes |
| [Model-requested checkpoints](../../../tests/harness/test_requested_compaction.py) | A journalled parallel batch, user steering, checklist state and read-only permissions survive a requested checkpoint and session resume |
| [Automatic compaction](../../../tests/harness/test_compaction.py) · `test_first_turn_auto_compaction`, `test_unknown_window_pruning_of_old_read_results` | Provider calls and saved checkpoints verify window-based and explicit token thresholds, including when the window is unknown |
| [Compaction](../../../tests/harness/test_compaction.py): `test_manual_compaction_keeps_recent_and_strips_thinking`, `test_cancelled_compaction_ends_run_without_retry`; [provider recovery](../../../tests/harness/test_compaction_protocols.py): `test_provider_overflow_recovery` | Structural/history integrity, cancellation and protocol overflow recovery; not arbitrary semantic retention |
| [Skills](../../../tests/features/test_skills.py): `test_skills_listed_and_forced`; [MCP](../../../tests/features/test_mcp_extension.py): `test_mcp_extension_reports_unavailable_servers_without_stopping`, `test_mcp_each_large_block_uses_originating_subagent_store` | Instruction selection, external-service failure isolation and result ownership |
| [test_observability.py](../../../tests/harness/test_observability.py): `test_main_request_header_is_persisted_before_dispatch_on_change` | Recorded configuration before dispatch |
| [test_observability.py](../../../tests/harness/test_observability.py): `test_retry_usage_includes_failed_attempt_without_double_counting_final` | Retry usage counted once; not billing reconciliation |
| [test_store_usage.py](../../../tests/harness/test_store_usage.py): `test_total_usage_counts_only_new_entries_and_follows_branch_switches` | Branch usage aggregation |
| [Diagnostics](../../../tests/harness/test_diagnostics.py): `test_redaction_covers_credentials_payloads_urls_and_exception_override`, `test_log_write_failure_keeps_original_diagnostic_on_stderr` | Redaction, persistence fallback and retention of the original failure |
| [Diagnostic history](../../../tests/harness/test_diagnostic_history.py) · [Recovery lifecycle](../../../tests/harness/test_recovery_lifecycle.py) | Users page through `/diagnostics` or look up errors by ID. Reading diagnostic history preserves model context, and recording a fault alone does not start a model turn. |
| [Extension loading](../../../tests/harness/test_extensions_e2e.py): `test_no_extensions_skips_all_optional_imports_and_preserves_core`, `test_disabled_extension_ids_skip_import_and_preserve_core` | Global and per-ID switches take effect before import and preserve core tools |
| [Extension loading](../../../tests/harness/test_extensions_e2e.py): `test_failed_extension_rolls_back_and_cleanup_continues`; [extension diagnostics](../../../tests/harness/test_extension_diagnostics.py): `test_extension_import_failure_is_saved_and_startup_continues` | Failed registration/load isolation and continued core availability |
| [test_compaction.py](../../../tests/harness/test_compaction.py) · `test_auto_compaction_and_task_share_request_budget` | Tasks and summaries share the model-call cap |

## Reproducing the focused checks

Use the locked development environment and existing pytest entry points:

```bash
uv sync --locked --dev
uv run --no-sync pytest -q tests/test_architecture_matrix.py
uv run --no-sync pytest -q tests/tools/test_builtin_contracts.py tests/tools/test_hashline_edit.py tests/tools/test_search.py tests/harness/test_output_paging.py tests/ai/test_validate.py
uv run --no-sync pytest -q tests/harness/test_diagnostics.py tests/harness/test_recovery_lifecycle.py tests/harness/test_harness_boundaries.py
```

Choose additional suites from the acceptance map for the changed behavior. Follow [execution acceptance](execution-acceptance.md) for native guarantees.
