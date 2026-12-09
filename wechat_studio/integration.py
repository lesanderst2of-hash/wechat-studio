"""Reviewable non-secret connection plans; this module never sends a request."""

from .composition import build_write_request, composition_binding
from .safety import WorkflowError, canonical, fingerprint


def model_plan(packet, cfg, *, connection=None, now):
    from .models import ChatCompletionsClient, DEFAULT_MOCK_CONNECTION, MockChatTransport

    if not isinstance(packet, dict) or set(packet) != {"topic", "evidence", "assets"}:
        raise WorkflowError("invalid_generation_input")
    client = ChatCompletionsClient(connection if connection is not None else DEFAULT_MOCK_CONNECTION,
                                   MockChatTransport([]))
    request = build_write_request(packet["topic"], packet["evidence"], packet["assets"], cfg=cfg, now=now)
    wire = client.build_wire_request(request)
    return {"inspection_only": True, "simulation": True, "network_calls": 0,
        "credentials_read": False, "state_mutations": 0, "actual_paid_usd": 0,
        "ready_for_paid_calls": False, "connection": client.binding,
        "composition_binding": composition_binding(client, cfg),
        "writer_request_hash": fingerprint(wire), "writer_request_bytes": len(canonical(wire).encode()),
        "input_tokens": None, "output_token_limit": wire.get("max_completion_tokens", wire.get("max_tokens")),
        "reviewer_request": "built_only_after_writer_content_is_validated",
        "provider_price_snapshot": None, "maximum_paid_cost_usd": None,
        "blockers": ["paid_calls_not_authorized", "provider_models_and_protocol_confirmation",
                     "source_data_transfer_authorization", "credential_provider_confirmation",
                     "provider_price_and_all_fee_components_confirmation",
                     "live_budget_reservation_settlement_and_unknown_result_recovery_not_enabled"],
        "limitations": ["input_structure_checked_not_independent_fact_verification",
                        "no_provider_compatibility_or_model_quality_validation",
                        "mock_budget_amounts_are_not_provider_prices"]}
