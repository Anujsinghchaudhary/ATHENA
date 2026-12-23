# Verification run

Fresh-clone check, run on 2026-12-23 against commit 9b5fd6a (the console redesign).

Environment: Windows host (build 26100), Docker Engine 29.10.2 (Linux containers), Docker Compose 5.8.1, uv 0.11.7,
Python 3.14.11. No `.env` file and no provider API keys (the stack ran in its default replay mode).

Commands, from an empty directory:

```bash
git clone <repo> athena-fresh
cd athena-fresh
docker compose up -d --build --wait     # 370 s including the image build
uv run pytest -v                        # creates .venv from uv.lock, then runs the suite
```

Result: 105 passed, 0 failed, 0 skipped, in 119 s (pytest exit code 0).

| Check | Test | Result |
| --- | --- | --- |
| Crash-resume | `tests/integration/test_crash_resume.py` | passed |
| Escalation across a full restart, decided through the UI | `tests/integration/test_escalation.py::test_paused_runs_survive_a_full_restart_and_follow_the_reviewer_decision` | passed |
| Console (sign-in, new run, roles, preferences, settings) | `tests/integration/test_console.py` (11 tests) | passed |
| Provider parity | `tests/unit/test_provider_parity.py` (6 tests) | passed |
| Fresh clone | this run | passed |

What the crash-resume run looked like in the audit log (from an earlier run of the same test):

```text
system:worker          decision_applied       {'decision': 'approve'}
                       <worker SIGKILLed after create_ticket committed, before the checkpoint>
system:worker          run_recovery_enqueued  {'trigger': 'recover:5d48ef6fb2f6'}
system:worker          run_resumed            {'from_checkpoint': '1f1fed08-c191-6a0d-8007-2a528304e790', 'next': ['tools']}
tool:create_ticket     tool_result            {'replayed': True}
tool:send_notification tool_result            {'replayed': False}
system:worker          run_completed
ledger (executions, replays): search_knowledge_base (1, 0), search_memory (1, 0), create_ticket (1, 1), send_notification (1, 0)
```

Full pytest output:

```text
============================= test session starts =============================
platform win32 -- Python 3.14.11, pytest-9.2.0, pluggy-1.7.0 -- <fresh-clone>\.venv\Scripts\python.exe
rootdir: <fresh-clone>
configfile: pyproject.toml
testpaths: tests
plugins: anyio-4.16.0, huggingface_hub-2.8.0, langsmith-0.18.2, timeout-2.4.0
timeout: 600.0s
timeout method: thread
timeout func_only: False
collecting ... collected 105 items

tests/integration/test_console.py::test_sign_in_rejects_a_bad_token_and_signs_out PASSED [  0%]
tests/integration/test_console.py::test_start_a_run_from_the_console_and_watch_it_pause PASSED [  1%]
tests/integration/test_console.py::test_requesters_see_runs_but_cannot_decide PASSED [  2%]
tests/integration/test_console.py::test_preferences_are_saved_per_user_and_apply_on_the_next_sign_in PASSED [  3%]
tests/integration/test_console.py::test_without_confirmation_a_decision_is_recorded_in_one_click PASSED [  4%]
tests/integration/test_console.py::test_settings_show_the_server_configuration_without_secrets PASSED [  5%]
tests/integration/test_console.py::test_invalid_preferences_are_rejected[body0] PASSED [  6%]
tests/integration/test_console.py::test_invalid_preferences_are_rejected[body1] PASSED [  7%]
tests/integration/test_console.py::test_invalid_preferences_are_rejected[body2] PASSED [  8%]
tests/integration/test_console.py::test_invalid_preferences_are_rejected[body3] PASSED [  9%]
tests/integration/test_console.py::test_step_budget_cannot_exceed_the_server_limit PASSED [ 10%]
tests/integration/test_crash_resume.py::test_killed_worker_resumes_from_last_checkpoint_without_repeating_tools PASSED [ 11%]
tests/integration/test_escalation.py::test_paused_runs_survive_a_full_restart_and_follow_the_reviewer_decision PASSED [ 12%]
tests/integration/test_escalation.py::test_decisions_require_authentication[None] PASSED [ 13%]
tests/integration/test_escalation.py::test_decisions_require_authentication[Bearer not-a-real-token] PASSED [ 14%]
tests/integration/test_escalation.py::test_requesters_cannot_decide PASSED [ 15%]
tests/integration/test_escalation.py::test_run_creation_is_idempotent PASSED [ 16%]
tests/integration/test_tracing_and_ledger.py::test_every_llm_call_tool_call_and_transition_is_traced PASSED [ 17%]
tests/integration/test_tracing_and_ledger.py::test_concurrent_duplicate_tool_calls_execute_once PASSED [ 18%]
tests/unit/test_adapters.py::test_openai_request_uses_stateless_responses_api_with_strict_tools PASSED [ 19%]
tests/unit/test_adapters.py::test_openai_replays_its_own_items_verbatim PASSED [ 20%]
tests/unit/test_adapters.py::test_openai_parses_function_calls_and_flags_bad_json PASSED [ 20%]
tests/unit/test_adapters.py::test_openai_incomplete_response_is_not_a_tool_turn PASSED [ 21%]
tests/unit/test_adapters.py::test_anthropic_request_merges_tool_results_into_one_user_turn PASSED [ 22%]
tests/unit/test_adapters.py::test_anthropic_stop_reasons[tool_use-tool_use] PASSED [ 23%]
tests/unit/test_adapters.py::test_anthropic_stop_reasons[end_turn-end_turn] PASSED [ 24%]
tests/unit/test_adapters.py::test_anthropic_stop_reasons[max_tokens-max_tokens] PASSED [ 25%]
tests/unit/test_adapters.py::test_anthropic_stop_reasons[refusal-refusal] PASSED [ 26%]
tests/unit/test_adapters.py::test_anthropic_stop_reasons[schema_enforcement_failed-error] PASSED [ 27%]
tests/unit/test_adapters.py::test_anthropic_stop_reasons[pause_turn-error] PASSED [ 28%]
tests/unit/test_adapters.py::test_anthropic_stop_reasons[model_context_window_exceeded-max_tokens] PASSED [ 29%]
tests/unit/test_adapters.py::test_http_errors_are_classified[429-TransientProviderError-_openai] PASSED [ 30%]
tests/unit/test_adapters.py::test_http_errors_are_classified[429-TransientProviderError-_anthropic] PASSED [ 31%]
tests/unit/test_adapters.py::test_http_errors_are_classified[503-TransientProviderError-_openai] PASSED [ 32%]
tests/unit/test_adapters.py::test_http_errors_are_classified[503-TransientProviderError-_anthropic] PASSED [ 33%]
tests/unit/test_adapters.py::test_http_errors_are_classified[408-TransientProviderError-_openai] PASSED [ 34%]
tests/unit/test_adapters.py::test_http_errors_are_classified[408-TransientProviderError-_anthropic] PASSED [ 35%]
tests/unit/test_adapters.py::test_http_errors_are_classified[400-PermanentProviderError-_openai] PASSED [ 36%]
tests/unit/test_adapters.py::test_http_errors_are_classified[400-PermanentProviderError-_anthropic] PASSED [ 37%]
tests/unit/test_adapters.py::test_http_errors_are_classified[401-PermanentProviderError-_openai] PASSED [ 38%]
tests/unit/test_adapters.py::test_http_errors_are_classified[401-PermanentProviderError-_anthropic] PASSED [ 39%]
tests/unit/test_adapters.py::test_connection_errors_are_transient[_openai] PASSED [ 40%]
tests/unit/test_adapters.py::test_connection_errors_are_transient[_anthropic] PASSED [ 40%]
tests/unit/test_adapters.py::test_messages_round_trip_through_json PASSED [ 41%]
tests/unit/test_console_format.py::test_relative_times[delta0-just now] PASSED [ 42%]
tests/unit/test_console_format.py::test_relative_times[delta1-42 s ago] PASSED [ 43%]
tests/unit/test_console_format.py::test_relative_times[delta2-5 min ago] PASSED [ 44%]
tests/unit/test_console_format.py::test_relative_times[delta3-3 h ago] PASSED [ 45%]
tests/unit/test_console_format.py::test_relative_times[delta4-yesterday] PASSED [ 46%]
tests/unit/test_console_format.py::test_relative_times[delta5-4 d ago] PASSED [ 47%]
tests/unit/test_console_format.py::test_relative_times[delta6-Nov 23] PASSED [ 48%]
tests/unit/test_console_format.py::test_relative_times[delta7-just now] PASSED [ 49%]
tests/unit/test_console_format.py::test_absolute_times_use_the_browser_time_zone PASSED [ 50%]
tests/unit/test_console_format.py::test_when_handles_iso_strings_and_missing_values PASSED [ 51%]
tests/unit/test_console_format.py::test_counts_and_filters PASSED        [ 52%]
tests/unit/test_console_format.py::test_one_line_and_short_id PASSED     [ 53%]
tests/unit/test_console_format.py::test_untrusted_names_never_reach_markdown_labels PASSED [ 54%]
tests/unit/test_console_format.py::test_event_labels_never_echo_unknown_tool_names PASSED [ 55%]
tests/unit/test_console_format.py::test_every_status_has_a_label_icon_and_color PASSED [ 56%]
tests/unit/test_console_format.py::test_preferences_defaults_and_validation PASSED [ 57%]
tests/unit/test_pins.py::test_direct_python_dependencies_are_pinned_and_match_the_lock PASSED [ 58%]
tests/unit/test_pins.py::test_container_images_are_pinned_by_digest PASSED [ 59%]
tests/unit/test_provider_parity.py::test_both_providers_produce_the_same_tool_call_sequence PASSED [ 60%]
tests/unit/test_provider_parity.py::test_tool_call_ids_differ_but_are_normalized PASSED [ 60%]
tests/unit/test_provider_parity.py::test_run_outcome[openai] PASSED      [ 61%]
tests/unit/test_provider_parity.py::test_run_outcome[anthropic] PASSED   [ 62%]
tests/unit/test_provider_parity.py::test_escalation_payloads_match_across_providers PASSED [ 63%]
tests/unit/test_provider_parity.py::test_provider_specific_items_are_kept_for_replay PASSED [ 64%]
tests/unit/test_state_machine.py::test_route_after_supervisor[overrides0-human_review] PASSED [ 65%]
tests/unit/test_state_machine.py::test_route_after_supervisor[overrides1-finalize] PASSED [ 66%]
tests/unit/test_state_machine.py::test_route_after_supervisor[overrides2-researcher] PASSED [ 67%]
tests/unit/test_state_machine.py::test_route_after_supervisor[overrides3-operator] PASSED [ 68%]
tests/unit/test_state_machine.py::test_route_after_supervisor[overrides4-supervisor] PASSED [ 69%]
tests/unit/test_state_machine.py::test_route_after_specialist[overrides0-human_review] PASSED [ 70%]
tests/unit/test_state_machine.py::test_route_after_specialist[overrides1-tools] PASSED [ 71%]
tests/unit/test_state_machine.py::test_route_after_specialist[overrides2-supervisor] PASSED [ 72%]
tests/unit/test_state_machine.py::test_route_after_specialist[overrides3-researcher] PASSED [ 73%]
tests/unit/test_state_machine.py::test_route_after_review[overrides0-finalize] PASSED [ 74%]
tests/unit/test_state_machine.py::test_route_after_review[overrides1-tools] PASSED [ 75%]
tests/unit/test_state_machine.py::test_route_after_review[overrides2-researcher] PASSED [ 76%]
tests/unit/test_state_machine.py::test_side_effect_pauses_and_approve_executes_exactly_once PASSED [ 77%]
tests/unit/test_state_machine.py::test_reject_stops_the_run_without_side_effects PASSED [ 78%]
tests/unit/test_state_machine.py::test_step_limit_escalates_and_approval_extends_the_budget PASSED [ 79%]
tests/unit/test_state_machine.py::test_step_limit_reject_stops PASSED    [ 80%]
tests/unit/test_state_machine.py::test_two_invalid_turns_escalate PASSED [ 80%]
tests/unit/test_state_machine.py::test_one_invalid_turn_is_retried_without_escalation PASSED [ 81%]
tests/unit/test_state_machine.py::test_researcher_cannot_call_side_effecting_tools_even_when_injected PASSED [ 82%]
tests/unit/test_state_machine.py::test_tools_node_refuses_unapproved_side_effects PASSED [ 83%]
tests/unit/test_state_machine.py::test_approval_is_bound_to_the_reviewed_arguments PASSED [ 84%]
tests/unit/test_tools_and_safety.py::test_every_tool_schema_is_strict PASSED [ 85%]
tests/unit/test_tools_and_safety.py::test_optional_fields_are_rejected_at_definition_time PASSED [ 86%]
tests/unit/test_tools_and_safety.py::test_side_effect_flags_and_allowlists PASSED [ 87%]
tests/unit/test_tools_and_safety.py::test_ticket_arguments_are_validated[arguments0] PASSED [ 88%]
tests/unit/test_tools_and_safety.py::test_ticket_arguments_are_validated[arguments1] PASSED [ 89%]
tests/unit/test_tools_and_safety.py::test_ticket_arguments_are_validated[arguments2] PASSED [ 90%]
tests/unit/test_tools_and_safety.py::test_ticket_arguments_are_validated[arguments3] PASSED [ 91%]
tests/unit/test_tools_and_safety.py::test_notifications_only_go_to_known_channels PASSED [ 92%]
tests/unit/test_tools_and_safety.py::test_untrusted_envelope_keeps_injected_text_inside_a_json_string PASSED [ 93%]
tests/unit/test_tools_and_safety.py::test_untrusted_envelope_is_truncated PASSED [ 94%]
tests/unit/test_tools_and_safety.py::test_transient_errors_are_retried_with_a_bound PASSED [ 95%]
tests/unit/test_tools_and_safety.py::test_permanent_errors_are_not_retried PASSED [ 96%]
tests/unit/test_tools_and_safety.py::test_replay_mode_fails_clearly_for_unrecorded_conversations PASSED [ 97%]
tests/unit/test_tools_and_safety.py::test_replay_cassette_only_intercepts_the_sdk_http_client PASSED [ 98%]
tests/unit/test_tools_and_safety.py::test_secrets_are_redacted_from_logs PASSED [ 99%]
tests/unit/test_tools_and_safety.py::test_settings_never_print_secrets PASSED [100%]

======================= 105 passed in 119.40s (0:01:59) =======================
```
