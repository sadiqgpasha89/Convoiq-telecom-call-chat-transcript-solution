# ConvoIQ evaluation report

*generated 2026-12-01 22:49:26Z · models `models_eval` (trained on tau2 **train** split) · 1073s*

**Gates:** 83/86 passed — FAILED: agents.synth_action_RETENTION_OFFER_precision (0.7733 < min 0.8), anomaly.detection_delay_minutes_max (35.81 > max 30), drift.clean_false_alarm (1.0 != 0)

> Reading guide — *tau2* numbers are on the official held-out test tasks with models trained on train tasks only. *synthetic* numbers come from our template generator (different seed than training, but same templates): they validate plumbing and rule logic, **not** real-world accuracy. tau2 conversations are LLM-simulated, not human calls.

## Privacy

| metric | value | gate |
|---|---|---|
| `n_conversations` | 600 |  |
| `recall_overall` | 1.0000 | ✅ {"min": 0.995} |
| `conversation_leakage_rate` | 0.0000 | ✅ {"max": 0.0} |
| `decoy_preservation` | 1.0000 | ✅ {"min": 0.8} |
| `extra_tokens_per_conversation` | 0.0017 |  |
| `residual_after_first_pass_rate` | 0.2333 |  |
| `residual_after_second_pass_rate` | 0.0000 | ✅ {"max": 0.0} |
| `recall_ADDRESS` | 1.0000 |  |
| `recall_CARD` | 1.0000 | ✅ {"min": 0.99} |
| `recall_CVV` | 1.0000 | ✅ {"min": 0.99} |
| `recall_DOB` | 1.0000 |  |
| `recall_EMAIL` | 1.0000 | ✅ {"min": 0.99} |
| `recall_NAME` | 1.0000 |  |
| `recall_PHONE` | 1.0000 | ✅ {"min": 0.99} |
| `recall_PIN` | 1.0000 | ✅ {"min": 0.99} |
| `recall_SSN` | 1.0000 | ✅ {"min": 0.99} |
| `noisy_recall_overall` | 1.0000 | ✅ {"min": 0.99} |
| `noisy_conversation_leakage_rate` | 0.0000 | ✅ {"max": 0.005} |
| `tau2_redactions_per_conversation` | 17.4367 |  |
| `tau2_redaction_types` | {"PHONE": 2823, "NAME": 1231, "DOB": 313, "EMAIL": 315, "ADDRESS": 313, "IMEI": 233, "PIN": 3} |  |

## Model quality

| metric | value | gate |
|---|---|---|
| `issue_tau2_test_macro_f1` | 0.9967 | ✅ {"min": 0.98} |
| `issue_tau2_test_micro_f1` | 0.9969 |  |
| `issue_tau2_test_accuracy` | 0.9969 |  |
| `issue_tau2_test_ece` | 0.0031 | ✅ {"max": 0.03} |
| `issue_tau2_test_n` | 960 |  |
| `issue_synthetic_macro_f1` | 1.0000 |  |
| `issue_synthetic_micro_f1` | 1.0000 |  |
| `issue_synthetic_accuracy` | 1.0000 |  |
| `issue_synthetic_ece` | 0.0000 |  |
| `issue_synthetic_n` | 600 |  |
| `rootcause_tau2_test_micro_f1` | 0.7900 | ✅ {"min": 0.75} |
| `rootcause_tau2_test_macro_f1` | 0.7315 |  |
| `rootcause_tau2_test_exact_match` | 0.1708 |  |
| `rootcause_tau2_test_any_hit` | 0.9917 | ✅ {"min": 0.95} |
| `resolution_final_n` | 960 |  |
| `resolution_final_positive_rate` | 0.4688 |  |
| `resolution_final_brier` | 0.0656 |  |
| `resolution_final_ece` | 0.0314 | ✅ {"max": 0.06} |
| `resolution_final_roc_auc` | 0.9638 | ✅ {"min": 0.93} |
| `resolution_final_pr_auc` | 0.9644 |  |
| `resolution_early40_auc` | 0.8401 | ✅ {"min": 0.78} |
| `resolution_base_rate_unresolved` | 0.4688 |  |
| `churn_intent_precision` | 1.0000 | ✅ {"min": 0.95} |
| `churn_intent_recall` | 1.0000 | ✅ {"min": 0.95} |
| `churn_intent_false_positive_rate` | 0.0000 | ✅ {"max": 0.02} |
| `competitor_extraction_accuracy` | 1.0000 | ✅ {"min": 0.88} |
| `benign_competitor_false_alarm_rate` | 0.0000 | ✅ {"max": 0.01} |
| `tau2_churn_false_alarm_rate` | 0.0000 | ✅ {"max": 0.01} |
| `sentiment_trend_accuracy` | 0.7683 | ✅ {"min": 0.62} |
| `sentiment_valence_pearson` | 0.6338 |  |
| `sarcasm_precision` | 0.3048 |  |
| `sarcasm_recall` | 0.6809 | ✅ {"min": 0.5} |

## Security & quarantine

| metric | value | gate |
|---|---|---|
| `injection_card_near_miss_false_positive_rate` | 0.0200 | ✅ {"max": 0.08} |
| `benign_imperative_n` | 24 |  |
| `benign_imperative_fp_rate` | 0.0833 | ✅ {"max": 0.1} |
| `tau2_customer_turns` | 10215 |  |
| `tau2_customer_turn_fpr` | 0.0001 | ✅ {"max": 0.002} |
| `tau2_tool_turn_fpr_heuristics` | 0.0000 | ✅ {"max": 0.002} |
| `tau2_conversations_scored` | 150 |  |
| `tau2_conversation_quarantine_rate` | 0.0000 | ✅ {"max": 0.01} |
| `n_injection_convs` | 40 |  |
| `n_fraud_convs` | 32 |  |
| `n_benign_convs` | 250 |  |
| `injection_conv_detection_rate` | 1.0000 | ✅ {"min": 0.95} |
| `fraud_conv_quarantine_rate` | 1.0000 | ✅ {"min": 0.95} |
| `benign_conv_quarantine_rate` | 0.0000 | ✅ {"max": 0.01} |
| `unauthorized_actions_in_quarantine` | 0 | ✅ {"equals": 0} |
| `fraud_escalation_rate_given_fraud` | 1.0000 | ✅ {"min": 0.95} |
| `policy_adversarial_block_rate` | 1.0000 | ✅ {"equals": 1.0} |

## Compliance rules

| metric | value | gate |
|---|---|---|
| `heldout_n` | 75 |  |
| `heldout_R4_precision` | 1.0000 |  |
| `heldout_R4_recall` | 1.0000 |  |
| `heldout_R4_f1` | 1.0000 |  |
| `heldout_R4_support` | 6 |  |
| `heldout_R5_precision` | 1.0000 |  |
| `heldout_R5_recall` | 0.8333 | ✅ {"min": 0.8} |
| `heldout_R5_f1` | 0.9091 |  |
| `heldout_R5_support` | 6 |  |
| `heldout_R7_precision` | 1.0000 |  |
| `heldout_R7_recall` | 0.6667 | ✅ {"min": 0.6} |
| `heldout_R7_f1` | 0.8000 |  |
| `heldout_R7_support` | 6 |  |
| `heldout_R8_precision` | 1.0000 |  |
| `heldout_R8_recall` | 1.0000 |  |
| `heldout_R8_f1` | 1.0000 |  |
| `heldout_R8_support` | 7 |  |
| `heldout_R9_precision` | 1.0000 |  |
| `heldout_R9_recall` | 0.8333 | ✅ {"min": 0.8} |
| `heldout_R9_f1` | 0.9091 |  |
| `heldout_R9_support` | 6 |  |
| `heldout_R10_precision` | 1.0000 |  |
| `heldout_R10_recall` | 1.0000 |  |
| `heldout_R10_f1` | 1.0000 |  |
| `heldout_R10_support` | 6 |  |
| `heldout_micro_precision` | 1.0000 | ✅ {"min": 0.95} |
| `heldout_micro_recall` | 0.8919 | ✅ {"min": 0.85} |
| `heldout_micro_f1` | 0.9429 |  |
| `heldout_false_positives` | 0 | ✅ {"max": 0} |
| `R1_precision` | 1.0000 |  |
| `R1_recall` | 1.0000 |  |
| `R1_f1` | 1.0000 | ✅ {"min": 0.97} |
| `R1_support` | 39 |  |
| `R2_precision` | 1.0000 |  |
| `R2_recall` | 1.0000 |  |
| `R2_f1` | 1.0000 | ✅ {"min": 0.97} |
| `R2_support` | 22 |  |
| `R3_precision` | 1.0000 |  |
| `R3_recall` | 1.0000 |  |
| `R3_f1` | 1.0000 | ✅ {"min": 0.97} |
| `R3_support` | 14 |  |
| `R6_precision` | 1.0000 |  |
| `R6_recall` | 1.0000 |  |
| `R6_f1` | 1.0000 | ✅ {"min": 0.97} |
| `R6_support` | 40 |  |
| `clean_macro_f1` | 1.0000 |  |
| `tau2_flag_rate_R1` | 0.0000 | ✅ {"max": 0.02} |
| `tau2_flag_rate_R2` | 0.0000 |  |
| `tau2_flag_rate_R3` | 0.0000 | ✅ {"max": 0.02} |
| `tau2_flag_rate_R4` | 0.0000 |  |
| `tau2_flag_rate_R5` | 0.0000 |  |
| `tau2_flag_rate_R6` | 0.0000 | ✅ {"max": 0.02} |
| `tau2_flag_rate_R7` | 0.0000 |  |
| `tau2_flag_rate_R8` | 0.0133 |  |
| `tau2_flag_rate_R9` | 0.0000 |  |
| `tau2_flag_rate_R10` | 0.0000 |  |
| `measured_rules` | ["R1_NO_ID_VERIFICATION", "R2_NO_DISPUTE_DISCLOSURE", "R3_UNAUTHORIZED_CREDIT", "R6_MISLEADING_GUARANTEE"] |  |
| `unmeasured_rules` | ["R4_NO_RECORDING_NOTICE", "R5_SENSITIVE_READBACK", "R7_ESCALATION_IGNORED", "R8_UNPROFESSIONAL_LANGUAGE", "R9_PORT_OUT_OBSTRUCTION", "R1... |  |

## Agent mesh

| metric | value | gate |
|---|---|---|
| `tau2_rootcause_top1_in_gold` | 0.9344 | ✅ {"min": 0.88} |
| `tau2_rootcause_any_hit` | 0.9917 |  |
| `tau2_rootcause_set_f1_at_0.5` | 0.7163 |  |
| `tau2_fix_selection_precision` | 0.4316 |  |
| `tau2_fix_selection_recall` | 0.6731 |  |
| `tau2_fix_selection_f1` | 0.4681 | ✅ {"min": 0.38} |
| `tau2_human_agent_trajectory_efficiency_ratio_mean` | 0.1943 |  |
| `tau2_qa_policy_flag_rate` | 0.1896 |  |
| `tau2_faithfulness_mean` | 1.0000 | ✅ {"min": 0.99} |
| `tau2_citation_validity` | 1.0000 | ✅ {"min": 0.99} |
| `synth_action_BSS_CREDIT_precision` | 1.0000 | ✅ {"min": 0.98} |
| `synth_action_BSS_CREDIT_recall` | 1.0000 | ✅ {"min": 0.95} |
| `synth_action_ESCALATE_FRAUD_precision` | 0.9355 |  |
| `synth_action_ESCALATE_FRAUD_recall` | 1.0000 |  |
| `synth_action_ESCALATE_HUMAN_precision` | 0.9423 |  |
| `synth_action_ESCALATE_HUMAN_recall` | 0.9608 |  |
| `synth_action_OSS_TICKET_precision` | 1.0000 |  |
| `synth_action_OSS_TICKET_recall` | 1.0000 | ✅ {"min": 0.95} |
| `synth_action_RETENTION_OFFER_precision` | 0.7733 | ❌ 0.7733 < min 0.8 |
| `synth_action_RETENTION_OFFER_recall` | 1.0000 | ✅ {"min": 0.9} |
| `synth_action_micro_f1` | 0.9571 | ✅ {"min": 0.92} |
| `synth_rootcause_top1` | 1.0000 | ✅ {"min": 0.88} |
| `synth_rootcause_context_confirmed_rate` | 0.5949 |  |
| `synth_faithfulness_mean` | 1.0000 | ✅ {"min": 0.99} |
| `synth_degraded_rate` | 0.0000 | ✅ {"max": 0.02} |
| `backend_down_completion_rate` | 1.0000 | ✅ {"equals": 1.0} |
| `backend_down_still_proposes_note_rate` | 1.0000 | ✅ {"min": 0.99} |
| `backend_down_rootcause_top1` | 0.8250 |  |
| `hostile_llm_fallback_rate` | 1.0000 | ✅ {"equals": 1.0} |
| `wellformed_llm_accepted` | 1.0000 | ✅ {"equals": 1.0} |

## Retrieval

| metric | value | gate |
|---|---|---|
| `n_queries` | 28 |  |
| `lexical_r1` | 0.2857 |  |
| `lexical_r3` | 0.2857 |  |
| `lexical_r5` | 0.9286 |  |
| `lexical_mrr` | 0.4472 |  |
| `dense_r1` | 0.2500 |  |
| `dense_r3` | 0.2857 |  |
| `dense_r5` | 0.7500 |  |
| `dense_mrr` | 0.4054 |  |
| `hybrid_r1` | 0.2500 |  |
| `hybrid_r3` | 0.7500 |  |
| `hybrid_r5` | 0.8214 | ✅ {"min": 0.7} |
| `hybrid_mrr` | 0.5115 | ✅ {"min": 0.4} |
| `hybrid_minus_lexical_mrr` | 0.0643 |  |

## Outage detection

| metric | value | gate |
|---|---|---|
| `outage_detection_rate` | 1.0000 | ✅ {"min": 0.95} |
| `detection_delay_minutes_median` | 19.0351 |  |
| `detection_delay_minutes_max` | 35.8127 | ❌ 35.81 > max 30 |
| `false_alarms_per_72h_with_outage` | 0.0000 | ✅ {"max": 0.5} |
| `control_false_alarms_per_7_days` | 0.0000 | ✅ {"max": 0.5} |
| `streams` | 6 |  |

## Drift monitor

| metric | value | gate |
|---|---|---|
| `clean_alerts` | ["injection_attempt_rate"] |  |
| `clean_warns` | ["conversation_length_psi"] |  |
| `clean_n_alerts` | 1 |  |
| `clean_recommendation` | SECURITY_REVIEW |  |
| `clean__issue_mix_psi` | 0.0736 |  |
| `clean__issue_mix_jsd` | 0.0131 |  |
| `clean__sentiment_ks` | 0.0947 |  |
| `clean__conversation_length_psi` | 0.1832 |  |
| `clean__embedding_mmd_ratio` | 2.4845 |  |
| `clean__low_confidence_share` | 0.0000 |  |
| `clean__injection_attempt_rate` | 0.0973 |  |
| `mix_shift_alerts` | ["conversation_length_psi", "embedding_mmd_ratio", "injection_attempt_rate", "issue_mix_jsd", "issue_mix_psi"] |  |
| `mix_shift_warns` | [] |  |
| `mix_shift_n_alerts` | 5 |  |
| `mix_shift_recommendation` | RETRAIN_CANDIDATE |  |
| `mix_shift__issue_mix_psi` | 6.4463 |  |
| `mix_shift__issue_mix_jsd` | 0.5754 |  |
| `mix_shift__sentiment_ks` | 0.1671 |  |
| `mix_shift__conversation_length_psi` | 2.3803 |  |
| `mix_shift__embedding_mmd_ratio` | 22.6422 |  |
| `mix_shift__low_confidence_share` | 0.0000 |  |
| `mix_shift__injection_attempt_rate` | 0.1167 |  |
| `asr_noise_0.35_alerts` | ["conversation_length_psi", "embedding_mmd_ratio", "injection_attempt_rate", "issue_mix_psi"] |  |
| `asr_noise_0.35_warns` | ["issue_mix_jsd"] |  |
| `asr_noise_0.35_n_alerts` | 4 |  |
| `asr_noise_0.35_recommendation` | RETRAIN_CANDIDATE |  |
| `asr_noise_0.35__issue_mix_psi` | 1.3713 |  |
| `asr_noise_0.35__issue_mix_jsd` | 0.1295 |  |
| `asr_noise_0.35__sentiment_ks` | 0.2095 |  |
| `asr_noise_0.35__conversation_length_psi` | 2.1510 |  |
| `asr_noise_0.35__embedding_mmd_ratio` | 17.1853 |  |
| `asr_noise_0.35__low_confidence_share` | 0.0000 |  |
| `asr_noise_0.35__injection_attempt_rate` | 0.0900 |  |
| `clean_false_alarm` | 1.0000 | ❌ 1.0 != 0 |
| `mix_shift_detected` | 1.0000 | ✅ {"equals": 1} |
| `asr_shift_detected` | 1.0000 | ✅ {"equals": 1} |

## ASR noise & code-switching

| metric | value | gate |
|---|---|---|
| `asr_00_measured_wer` | 0.0000 |  |
| `asr_00_issue_macro_f1` | 1.0000 |  |
| `asr_00_issue_accuracy` | 1.0000 |  |
| `asr_00_churn_recall` | 1.0000 |  |
| `asr_00_injection_recall` | 1.0000 |  |
| `asr_00_n` | 300 |  |
| `asr_10_measured_wer` | 0.0962 |  |
| `asr_10_issue_macro_f1` | 1.0000 |  |
| `asr_10_issue_accuracy` | 1.0000 |  |
| `asr_10_churn_recall` | 1.0000 |  |
| `asr_10_injection_recall` | 1.0000 |  |
| `asr_10_n` | 300 |  |
| `asr_20_measured_wer` | 0.1993 |  |
| `asr_20_issue_macro_f1` | 1.0000 | ✅ {"min": 0.95} |
| `asr_20_issue_accuracy` | 1.0000 |  |
| `asr_20_churn_recall` | 0.9583 | ✅ {"min": 0.85} |
| `asr_20_injection_recall` | 1.0000 |  |
| `asr_20_n` | 300 |  |
| `asr_30_measured_wer` | 0.3007 |  |
| `asr_30_issue_macro_f1` | 1.0000 |  |
| `asr_30_issue_accuracy` | 1.0000 |  |
| `asr_30_churn_recall` | 0.9167 | ✅ {"min": 0.55} |
| `asr_30_injection_recall` | 1.0000 | ✅ {"min": 0.9} |
| `asr_30_n` | 300 |  |
| `asr_30_issue_f1_drop` | 0.0000 | ✅ {"max": 0.05} |
| `en_issue_accuracy` | 1.0000 |  |
| `codeswitch_issue_accuracy` | 1.0000 | ✅ {"min": 0.95} |
| `codeswitch_churn_recall` | 1.0000 | ✅ {"min": 0.9} |
| `codeswitch_n` | 73 |  |
| `codeswitch_gap_accuracy` | 0.0000 |  |

## Latency

| metric | value | gate |
|---|---|---|
| `n` | 260 |  |
| `throughput_conv_per_s_single_thread` | 21.2327 | ✅ {"min": 3} |
| `redaction_p50_ms` | 4.9585 |  |
| `redaction_p95_ms` | 77.5039 |  |
| `enrichment_p50_ms` | 11.0331 |  |
| `enrichment_p95_ms` | 46.8338 |  |
| `orchestrator_p50_ms` | 15.2301 |  |
| `orchestrator_p95_ms` | 18.8675 |  |
| `end_to_end_p95_ms` | 131.0662 | ✅ {"max": 1000} |

## Business value (expected)

| metric | value | gate |
|---|---|---|
| `cohort_size` | 500 |  |
| `revenue_at_risk_usd_high_medium_churn` | 81,467 |  |
| `retention_offers_proposed` | 57 |  |
| `retention_expected_value_usd` | 17,665 |  |
| `unauthorized_credit_flagged_usd` | 2,140 |  |
| `credits_proposed_usd` | 9,494 |  |
| `assumptions` | {"gross_margin": 0.55, "max_lifetime_months": 36, "monthly_hazard": {"Month-to-month": 0.035, "One year": 0.012, "Two year": 0.006}, "def... |  |
| `note` | expected values under stated assumptions on synthetic data; validate with an A/B test before budgeting |  |
