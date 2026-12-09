"""Bounded Chat Completions protocol adapters, with an offline default.

The wire contract follows the official OpenAI Chat Completions/Structured Outputs
references fetched 2026-10-19. A compatible provider's support is not inferred:
response mode, models, token field and endpoint must be explicitly configured.
No constructor performs IO or reads credentials. Live dispatch needs a separate
explicit allow_paid flag, an exact host allowlist and an injected token callback.
The production workflow still needs its own price/budget and paid-mode gates.
Live HTTPS dispatch for Gemini has been removed. Callers use MockChatTransport
or a caller-supplied response list. This module does not read proxy variables.
"""

import copy
import ipaddress
import json
import re
from urllib.parse import urlsplit

from .safety import WorkflowError, canonical, fingerprint, https_url, screen_secrets

PROTOCOL_VERSION = "chat-completions-text-v1"
MAX_REQUEST_BYTES = 200_000
MAX_RESPONSE_BYTES = 1_000_000
_PROFILE = {"endpoint", "provider", "writer_model", "reviewer_model", "response_format",
            "max_completion_tokens", "token_field"}
DEFAULT_MOCK_CONNECTION = {
    "endpoint": "https://models.example.com/v1/chat/completions", "provider": "offline_contract",
    "writer_model": "mock-writer", "reviewer_model": "mock-reviewer", "response_format": "json_schema",
    "max_completion_tokens": 4096, "token_field": "max_completion_tokens",
}


def _bytes(value, maximum, error="composition_request_invalid"):
    try:
        data = canonical(value).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise WorkflowError(error) from None
    if len(data) > maximum:
        raise WorkflowError(error)
    return data


def _endpoint(value):
    try:
        https_url(value)
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if (parsed.query or parsed.fragment or value.endswith("#") or "?" in value
                or len(value) > 2000 or host.endswith(".")
                or not re.fullmatch(r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", host)
                or not parsed.path.startswith("/")
                or not re.fullmatch(r"/[A-Za-z0-9_./-]*", parsed.path)
                or any(p in (".", "..") for p in parsed.path.split("/"))):
            raise ValueError()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError()
    except (WorkflowError, TypeError, ValueError):
        raise WorkflowError("composition_endpoint_invalid") from None
    return parsed


def validate_connection(connection):
    """Validate and return a detached non-sensitive profile; no discovery/default model."""
    if not isinstance(connection, dict) or set(connection) != _PROFILE:
        raise WorkflowError("composition_connection_invalid")
    _bytes(connection, 10_000, "composition_connection_invalid")
    screen_secrets(connection)
    _endpoint(connection["endpoint"])
    for key in ("provider", "writer_model", "reviewer_model"):
        if not isinstance(connection[key], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}", connection[key]):
            raise WorkflowError("composition_connection_invalid")
    if (connection["response_format"] not in ("json_schema", "json_object")
            or connection["token_field"] not in ("max_completion_tokens", "max_tokens")
            or type(connection["max_completion_tokens"]) is not int
            or not 1 <= connection["max_completion_tokens"] <= 128_000):
        raise WorkflowError("composition_connection_invalid")
    return copy.deepcopy(connection)


def _json(data, error):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise WorkflowError(error)
            result[key] = value
        return result
    def constant(_):
        raise WorkflowError(error)
    try:
        value = json.loads(data, object_pairs_hook=pairs, parse_constant=constant)
    except (json.JSONDecodeError, UnicodeError, RecursionError, TypeError):
        raise WorkflowError(error) from None
    if not isinstance(value, dict):
        raise WorkflowError(error)
    return value


class MockChatTransport:
    """Consume caller-supplied Chat Completions JSON envelopes, without topic binding."""
    simulation = True

    def __init__(self, responses):
        if (not isinstance(responses, list) or len(responses) > 100
                or any(not isinstance(r, dict) for r in responses)):
            raise WorkflowError("composition_mock_responses_invalid")
        _bytes(responses, 5_000_000, "composition_mock_responses_invalid")
        self._responses, self.calls = copy.deepcopy(responses), []

    def post(self, endpoint, payload, *, allow_paid=False):
        if self.simulation is not True:
            raise WorkflowError("composition_transport_invalid")
        if not self._responses:
            raise WorkflowError("composition_mock_responses_exhausted")
        self.calls.append({"endpoint_hash": fingerprint(endpoint), "request_hash": fingerprint(payload)})
        return copy.deepcopy(self._responses.pop(0))


class ChatCompletionsClient:
    def __init__(self, connection, transport, *, allow_paid=False):
        self._connection = validate_connection(connection)
        if (type(transport) is not MockChatTransport or type(allow_paid) is not bool
                or transport.simulation is not True):
            raise WorkflowError("composition_transport_invalid")
        self.transport, self._allow_paid = transport, allow_paid

    @property
    def simulation(self):
        return type(self.transport) is MockChatTransport and self.transport.simulation is True

    @property
    def binding(self):
        return {"protocol_version": PROTOCOL_VERSION, "connection": copy.deepcopy(self._connection),
                "connection_hash": fingerprint(self._connection)}

    def build_wire_request(self, request):
        _bytes(request, MAX_REQUEST_BYTES)
        screen_secrets(request)
        if not isinstance(request, dict) or request.get("stage") not in ("writer", "reviewer", "revision"):
            raise WorkflowError("composition_request_invalid")
        stage = request["stage"]
        if request.get("role") != {"writer": "writer", "reviewer": "independent_reviewer",
                                   "revision": "reviser"}[stage]:
            raise WorkflowError("composition_request_invalid")
        messages = copy.deepcopy(request.get("messages"))
        if (not isinstance(messages, list) or not 2 <= len(messages) <= 20
                or any(not isinstance(m, dict) or set(m) != {"role", "content"}
                       or not isinstance(m["content"], str) or not m["content"].strip() for m in messages)
                or messages[0]["role"] not in ("system", "developer")
                or any(m["role"] != "user" for m in messages[1:])):
            raise WorkflowError("composition_request_invalid")
        declared = request.get("response_format")
        if (not isinstance(declared, dict) or set(declared) != {"type", "name", "strict", "schema"}
                or declared["type"] != "json_schema" or declared["strict"] is not True
                or not isinstance(declared["name"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", declared["name"])
                or not isinstance(declared["schema"], dict) or declared["schema"].get("type") != "object"):
            raise WorkflowError("composition_request_invalid")
        if self._connection["response_format"] == "json_schema":
            response_format = {"type": "json_schema", "json_schema": {
                "name": declared["name"], "strict": True, "schema": copy.deepcopy(declared["schema"])}}
        else:
            response_format = {"type": "json_object"}
            messages[0]["content"] += ("\nReturn only a JSON object matching this application schema. "
                                       "RESPONSE_SCHEMA_JSON:\n" + canonical(declared["schema"]))
        wire = {"messages": messages, "model": self._connection["writer_model" if stage in ("writer", "revision") else "reviewer_model"],
                "response_format": response_format, "stream": False,
                self._connection["token_field"]: self._connection["max_completion_tokens"]}
        _bytes(wire, MAX_REQUEST_BYTES)
        return wire

    def _result(self, request, wire, raw):
        _bytes(raw, MAX_RESPONSE_BYTES, "composition_response_invalid")
        if not isinstance(raw, dict) or raw.get("error") is not None:
            raise WorkflowError("composition_response_invalid")
        choices, usage = raw.get("choices"), raw.get("usage")
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            raise WorkflowError("composition_response_invalid")
        choice = choices[0]
        if type(choice.get("index")) is not int or choice["index"] != 0 or choice.get("finish_reason") != "stop":
            raise WorkflowError("composition_finish_not_stop")
        message = choice.get("message")
        if not isinstance(message, dict) or message.get("role") != "assistant":
            raise WorkflowError("composition_response_invalid")
        if message.get("tool_calls") not in (None, []) or message.get("function_call") is not None:
            raise WorkflowError("composition_tool_calls_forbidden")
        counts = ("prompt_tokens", "completion_tokens", "total_tokens")
        if usage is None:
            # A live Gemini reply can omit usage. A present but inconsistent
            # usage object is still rejected. Mock replies keep the strict check.
            if self.simulation:
                raise WorkflowError("composition_usage_invalid")
            usage_record = {key: None for key in counts}
            usage_basis = "provider_omitted_usage"
        elif (not isinstance(usage, dict) or any(type(usage.get(k)) is not int or not 0 <= usage[k] <= 1_000_000_000 for k in counts)
                or usage["total_tokens"] != usage["prompt_tokens"] + usage["completion_tokens"]
                or usage["completion_tokens"] > self._connection["max_completion_tokens"]):
            raise WorkflowError("composition_usage_invalid")
        else:
            usage_record = {key: usage[key] for key in counts}
            usage_basis = "mock_wire_response_not_billed" if self.simulation else "provider_reported_unpriced"
        refusal = message.get("refusal")
        if refusal is not None and (not isinstance(refusal, str) or not refusal.strip()):
            raise WorkflowError("composition_response_invalid")
        content = message.get("content")
        if refusal is None:
            if not isinstance(content, str) or not content.strip():
                raise WorkflowError("composition_response_invalid")
            parsed = _json(content, "composition_response_invalid")
            screen_secrets(parsed)
        else:
            content = None
        reported_model = raw.get("model")
        if isinstance(reported_model, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,199}", reported_model):
            try:
                screen_secrets(reported_model)
            except WorkflowError:
                reported_model = None
        else:
            reported_model = None
        receipt = {"provider": self._connection["provider"], "model": wire["model"],
                   "requested_model": wire["model"], "reported_model": reported_model,
                   "stage": request["stage"], "role": request["role"], "simulation": self.simulation,
                   "protocol_version": PROTOCOL_VERSION, "connection_hash": fingerprint(self._connection),
                   "prompt_hash": fingerprint({"messages": wire["messages"], "response_format": wire["response_format"]}),
                   "request_hash": fingerprint(wire), "response_hash": fingerprint(raw),
                   "usage": {**usage_record, "simulation": self.simulation, "basis": usage_basis},
                   "actual_cost_usd": 0 if self.simulation else None, "billing_possible": not self.simulation,
                   "paid_calls": 0 if self.simulation else 1, "network_calls": 0 if self.simulation else 1}
        identifier = raw.get("id")
        if isinstance(identifier, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", identifier):
            try:
                screen_secrets(identifier)
            except WorkflowError:
                pass
            else:
                receipt["provider_response_id"] = identifier
        return {"content": content, "refusal": "model_refusal" if refusal is not None else None, "receipt": receipt}

    def complete(self, request):
        wire = self.build_wire_request(request)
        if type(self.transport) is not MockChatTransport or self.transport.simulation is not True:
            raise WorkflowError("composition_transport_invalid")
        raw = self.transport.post(self._connection["endpoint"], wire, allow_paid=self._allow_paid)
        try:
            return self._result(request, wire, raw)
        except WorkflowError:
            if not self.simulation:
                raise WorkflowError("composition_result_unknown") from None
            raise
