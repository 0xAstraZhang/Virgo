# How design choices affect behavior

[Documentation](../README.md) · [Architecture](architecture.md) · [简体中文](../../zh-CN/development/axiomatic-design.md)

A task and its conversation summary share a model-call budget. With a limit of two calls, a summary due after the first call uses the last one. The task has to stop there. This example illustrates the design question behind this page. When one setting changes, which outcomes should change with it, and which should stay the same?

## Requirements, implementation, and constraints

Users need a lightweight, extensible terminal assistant for exploring and editing code, running commands, and resuming work across supported platforms (CA0). Virgo’s overall goal (FR0) is to collaborate on those tasks within the user’s authorization and resource limits, saving enough state to continue later. To do that, `AgentSession` assembles the layers that let the model and tools work together (DP0).

A functional requirement (FR) describes an observable result. For example, reopening a session should let the user continue the conversation. A design parameter (DP) describes an implementation choice. For session recovery, Virgo stores history as a tree in a locked JSONL file and appends each new record. The [requirements catalog](functional-requirements.md) groups 43 outcomes into eight topics and lists the implementation and acceptance conditions for each. An ID stays with its outcome even if the implementation moves from core to an extension.

## What limits must the implementation respect?

- **C1 Accidental mistakes.** Execution guardrails cover occasional mistakes by a well-aligned model. Malicious code, deliberate evasion, and prompt-injection attack chains fall outside their scope. [Guardrail threat model](../decisions/001-guardrail-threat-model.md)
- **C2 Response time.** On Tier 1 hosts, the targets are at most 5 seconds for cold start plus the first Shell command, 2 seconds for a repeated short command, and 250 milliseconds for a Broker read. The last two should have constant overhead as the repository grows. Unconfigured optional SDKs should add no import cost at startup. [Execution acceptance](execution-acceptance.md)
- **C3 Platforms.** Virgo supports Linux, macOS, supported Windows 11 with an unelevated account, and Windows with WSL2, using Python 3.11 or later. Native isolation requires checks on the corresponding host. [Native sandbox backends](../decisions/003-native-sandbox-backends.md)
- **C4 Work limits.** Model requests and assistant turns must respect configured caps. Operations that share a model-call or Web-call allowance must count against the same limit.

Two behaviors must hold when the implementation changes.

- **I1 Execution failures.** Virgo blocks execution when native isolation is unavailable. An interactive user can choose No-Limit for one operation and keep the session’s original mode. Virgo never automatically retries a command that may already have started. [Execution boundaries](../decisions/002-execution-boundaries-and-broker-tools.md)
- **I2 Save failures.** A failure while loading an extension, reporting a diagnostic, or displaying a result must preserve the original outcome and session state. If saving session history itself fails, Virgo must stop further work. [Durable session state](../decisions/005-runtime-layering-and-durable-state.md)

**I3 Caching.** The current strategy appends ordinary turns to history and keeps system instructions and retained sections fixed between compactions. A different strategy could serve the same goals of low latency, manageable cost, and conversation continuity. [Context compaction](../decisions/006-three-layer-provider-agnostic-compaction.md)

## How can we tell whether two features affect each other?

Start with the code structure. The [architecture tests](../../../tests/test_architecture_matrix.py) read Python import statements, including those inside functions and `TYPE_CHECKING` blocks. They check for cycles, layer order, imports between selected peers, and specific uses of interfaces across layers. At runtime, components can also [load extensions dynamically](../../../src/virgo/harness/extensions.py), call callbacks, change shared state, or draw on the same budget. Those relationships need separate checks.

Then look at behavior. Keep the task and inputs fixed, change a setting, replace a component, or introduce a failure, and observe another outcome. The tables use catalog IDs so readers can find the relevant design choice and requirement. [Functional acceptance](functional-acceptance.md) gives the conditions and tests for each case.

### Changes the design requires

| Design choice varied | Requirement observed | What the test checks | Test |
| --- | --- | --- | --- |
| DP-E.4 | FR-E.1 | At the low compaction threshold, varying the call cap changes whether the next ordinary request is dispatched. | `test_auto_compaction_and_task_share_request_budget` |
| DP-F.4 | FR-E.1 | With a fixed cap of two, varying the compaction trigger changes whether the task or summary consumes the remaining call. | `test_auto_compaction_and_task_share_request_budget` |
| DP-E.4 | FR-F.4 | With a summary due, varying the cap changes whether a summary checkpoint is produced. | `test_auto_compaction_and_task_share_request_budget` |
| DP-F.1 | FR-E.1 | Injected authoritative history write failure blocks further requests while preserving unsaved history (fault scenario). | `test_failed_save_stops_requests_and_keeps_history` |
| DP-D.1 | FR-F.3 | Changing the mode and restoring it changes the write boundary in the same request context. | `test_permission_switch_updates_requests_and_restores_the_original_prefix` |
| DP-D.6 | FR-H.1 | The same project extension executes only with the explicit external trust choice. | `test_project_extensions_require_trust_outside_the_project` |

### Outcomes that should hold under the tested conditions

| Design choice varied | Requirement observed | What the test checks | Test |
| --- | --- | --- | --- |
| DP-A.4 | FR-D.3 | With the workspace, policy, request, and answers fixed, switching to terminal input preserves the file approval decisions. | `test_direct_file_approval_persists_in_session_and_preserves_the_mode` |
| DP-H.1 | FR-G.5 | Rename the registered and declared diagnostic query tool; the new reference is followed successfully. | `test_renamed_query_reference_can_be_followed_by_the_model` |
| DP-H.1 | FR-G.6 | Rename the declared query tool; pending and checkpoint references use the new name. | `test_pending_evidence_uses_the_declared_query_name`; `test_compaction_checkpoint_uses_the_declared_query_name` |
| DP-H.1 | FR-G.4 | Disable the lookup extension; the diagnostic log remains available. | `test_model_diagnostics_feature_can_be_disabled_without_disabling_logs` |
| DP-A.1 | FR-G.4 | Inject failure in UI printing of a diagnostic; the persisted original error remains identifiable and deduplicated. | `test_failing_ui_does_not_destroy_original_error_or_recurse` |

The six known effects can be put in order. For example, set the call cap first, then check whether a summary can run, then check whether the task can continue. The known relationships contain no cycle. Grouping everything under “tasks” and “summaries” would hide the shared allowance behind their interaction. Untested combinations remain unknown.

## What do the design axioms tell us here?

The **independence axiom** asks what else needs adjusting when one design choice changes. If each choice affects only its own requirement, the choices can be set independently. If the effects run in one direction, set the upstream choices first. The tests cover only some combinations. When reviewing a change, ask whether each observed effect is necessary. Tasks and summaries must share their allowance, project extensions require trust, results must stay tied to their origin, and failed history saves must stop further requests.

The **information axiom** asks how often all requirements can be met together under the specified conditions. A higher probability means lower information content. Multiplying individual success rates to estimate joint success would require evidence that the outcomes are independent. The existing tests check specific inputs. Estimating overall success on real tasks would require representative tasks and measurements.

[MIT Axiomatic Design Group definitions](https://web.mit.edu/axiom/www/introduction.shtml), [Suh's introduction](https://web.mit.edu/2.882/www/chapter1/chapter1.htm), and [MIT research on leaf-level decomposition and re-sequencing](https://web.mit.edu/pccs/pub/2003/melvin-manufacturing.pdf).
