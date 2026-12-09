"""Generic Chat Completions contract tests; all credentials and network IO are fake."""

import copy
import json
import os
import socket
import ssl
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from wechat_studio.models import (DEFAULT_MOCK_CONNECTION, ChatCompletionsClient,
    MockChatTransport, validate_connection)
from wechat_studio.safety import WorkflowError, canonical, fingerprint

PUBLIC = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', ('93.184.216.34', 443))
FAKE_KEY = 'test-only-unissued-credential'


def request(stage='writer', topic='an-independent-topic'):
    return {'stage': stage, 'role': 'writer' if stage == 'writer' else 'independent_reviewer',
            'messages': [{'role': 'system', 'content': 'Return the requested JSON only.'},
                         {'role': 'user', 'content': json.dumps({'topic': topic})}],
            'response_format': {'type': 'json_schema', 'name': 'candidate', 'strict': True,
                'schema': {'type': 'object', 'properties': {'topic': {'type': 'string'}},
                           'required': ['topic'], 'additionalProperties': False}}}


def envelope(topic='an-independent-topic'):
    return {'id': 'chatcmpl-unit-test', 'model': 'mock-writer',
            'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
                'role': 'assistant', 'content': json.dumps({'topic': topic}), 'refusal': None}}],
            'usage': {'prompt_tokens': 100, 'completion_tokens': 20, 'total_tokens': 120}}


class Response:
    def __init__(self, body=None, headers=None, status=200, close_error=False):
        self.body = body if body is not None else canonical(envelope()).encode()
        self.headers = headers if headers is not None else [('Content-Type', 'application/json; charset=utf-8')]
        self.status, self.closed, self.close_error = status, False, close_error

    def getheaders(self):
        return self.headers

    def read1(self, count):
        result, self.body = self.body[:count], self.body[count:]
        return result

    def close(self):
        self.closed = True
        if self.close_error:
            raise RuntimeError(FAKE_KEY)


class ModelContractTests(unittest.TestCase):
    def test_profile_is_strict_nonsensitive_and_detached(self):
        original = copy.deepcopy(DEFAULT_MOCK_CONNECTION)
        checked = validate_connection(original)
        checked['writer_model'] = 'other-model'
        self.assertEqual(original['writer_model'], 'mock-writer')
        for change in ({'api_key': FAKE_KEY}, {'token_field': 'guess'}, {'response_format': 'auto'},
                       {'max_completion_tokens': True}, {'max_completion_tokens': 0},
                       {'writer_model': ''}, {'endpoint': 'http://models.example.com/v1/chat/completions'}):
            with self.subTest(change=change), self.assertRaises(WorkflowError):
                validate_connection({**original, **change})
        missing = copy.deepcopy(original)
        missing.pop('token_field')
        with self.assertRaisesRegex(WorkflowError, 'composition_connection_invalid'):
            validate_connection(missing)

    def test_build_wire_request_has_explicit_schema_tokens_and_separate_role_models(self):
        client = ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, MockChatTransport([]))
        first, second = client.build_wire_request(request()), client.build_wire_request(request('reviewer'))
        self.assertEqual(first['model'], 'mock-writer')
        self.assertEqual(second['model'], 'mock-reviewer')
        self.assertEqual(first['response_format'], {'type': 'json_schema', 'json_schema': {
            'name': 'candidate', 'strict': True, 'schema': request()['response_format']['schema']}})
        self.assertEqual(first['max_completion_tokens'], 4096)
        self.assertIs(first['stream'], False)
        self.assertNotIn('store', first)
        self.assertNotIn('tools', first)

    def test_json_object_mode_keeps_schema_in_trusted_instruction_and_explicit_token_field(self):
        profile = {**DEFAULT_MOCK_CONNECTION, 'response_format': 'json_object', 'token_field': 'max_tokens'}
        wire = ChatCompletionsClient(profile, MockChatTransport([])).build_wire_request(request())
        self.assertEqual(wire['response_format'], {'type': 'json_object'})
        self.assertIn('RESPONSE_SCHEMA_JSON:', wire['messages'][0]['content'])
        self.assertIn(canonical(request()['response_format']['schema']), wire['messages'][0]['content'])
        self.assertEqual(wire['max_tokens'], 4096)
        self.assertNotIn('max_completion_tokens', wire)
        self.assertEqual(wire['messages'][1], request()['messages'][1])

    def test_arbitrary_topics_use_given_responses_without_fixture_topic_binding(self):
        transport = MockChatTransport([envelope('topic-one'), envelope('topic-two')])
        client = ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, transport)
        first = client.complete(request(topic='topic-one'))
        second = client.complete(request('reviewer', topic='topic-two'))
        self.assertEqual(json.loads(first['content'])['topic'], 'topic-one')
        self.assertEqual(json.loads(second['content'])['topic'], 'topic-two')
        self.assertEqual(second['receipt']['model'], 'mock-reviewer')
        self.assertEqual(second['receipt']['requested_model'], 'mock-reviewer')
        self.assertEqual(second['receipt']['reported_model'], 'mock-writer')
        receipt = first['receipt']
        self.assertEqual(receipt['request_hash'], fingerprint(client.build_wire_request(request(topic='topic-one'))))
        self.assertTrue(receipt['simulation'])
        self.assertTrue(receipt['usage']['simulation'])
        self.assertEqual(receipt['actual_cost_usd'], 0)
        self.assertEqual(receipt['paid_calls'], 0)
        self.assertEqual(receipt['network_calls'], 0)
        self.assertEqual(receipt['provider_response_id'], 'chatcmpl-unit-test')
        self.assertNotIn('topic-one', canonical(receipt))
        self.assertNotIn('topic-one', canonical(transport.calls))

    def test_reported_model_is_distinct_from_request_and_never_inferred(self):
        for reported in (None, {}, 'untrusted model name', 'vendor-model-snapshot'):
            raw = envelope()
            raw['model'] = reported
            client = ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, MockChatTransport([raw]))
            receipt = client.complete(request())['receipt']
            self.assertEqual(receipt['requested_model'], 'mock-writer')
            self.assertEqual(receipt['reported_model'], reported if reported == 'vendor-model-snapshot' else None)

    def test_binding_is_detached_and_simulation_cannot_be_forged(self):
        original = copy.deepcopy(DEFAULT_MOCK_CONNECTION)
        client = ChatCompletionsClient(original, MockChatTransport([]))
        bound = client.binding
        bound['connection']['endpoint'] = 'https://evil.example/v1/chat/completions'
        original['writer_model'] = 'other'
        self.assertEqual(client.binding['connection']['writer_model'], 'mock-writer')
        self.assertEqual(client.binding['connection_hash'], fingerprint(DEFAULT_MOCK_CONNECTION))
        with self.assertRaises(AttributeError):
            client.simulation = False
        class PretendMock:
            simulation = True
        with self.assertRaisesRegex(WorkflowError, 'composition_transport_invalid'):
            ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, PretendMock())
        client.transport.simulation = False
        with self.assertRaisesRegex(WorkflowError, 'composition_transport_invalid'):
            client.complete(request())

    def test_empty_response_list_is_valid_for_dry_planning_but_never_dispatches(self):
        transport = MockChatTransport([])
        client = ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, transport)
        client.build_wire_request(request())
        with self.assertRaisesRegex(WorkflowError, 'composition_mock_responses_exhausted'):
            client.complete(request())
        self.assertEqual(transport.calls, [])

    def test_truncation_multiple_choices_tools_and_invalid_usage_are_rejected_without_retry(self):
        cases = []
        for reason in ('length', 'content_filter', 'tool_calls', None):
            bad = envelope()
            bad['choices'][0]['finish_reason'] = reason
            cases.append((bad, 'composition_finish_not_stop'))
        bad = envelope()
        bad['choices'] *= 2
        cases.append((bad, 'composition_response_invalid'))
        bad = envelope()
        bad['choices'][0]['message']['tool_calls'] = [{'id': 'tool'}]
        cases.append((bad, 'composition_tool_calls_forbidden'))
        for change in ({'prompt_tokens': True}, {'completion_tokens': -1}, {'total_tokens': 1},
                       {'completion_tokens': 4097, 'total_tokens': 4197}):
            bad = envelope()
            bad['usage'].update(change)
            cases.append((bad, 'composition_usage_invalid'))
        missing = envelope()
        missing.pop('usage')
        cases.append((missing, 'composition_usage_invalid'))
        for bad, error in cases:
            transport = MockChatTransport([bad, envelope()])
            with self.subTest(error=error), self.assertRaisesRegex(WorkflowError, error):
                ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, transport).complete(request())
            self.assertEqual(len(transport.calls), 1)

    def test_refusal_is_fixed_flag_and_raw_provider_text_is_not_returned(self):
        raw = envelope()
        raw['choices'][0]['message'].update(content=None, refusal='refused: '+FAKE_KEY)
        result = ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, MockChatTransport([raw])).complete(request())
        self.assertEqual(result['refusal'], 'model_refusal')
        self.assertIsNone(result['content'])
        self.assertNotIn(FAKE_KEY, canonical(result))

    def test_malformed_content_and_duplicate_json_fields_are_rejected(self):
        for content in ('{oops', '[]', '{"topic":1,"topic":2}', '{"topic":NaN}'):
            raw = envelope()
            raw['choices'][0]['message']['content'] = content
            with self.subTest(content=content), self.assertRaisesRegex(WorkflowError, 'composition_response_invalid'):
                ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, MockChatTransport([raw])).complete(request())

    def test_untrusted_request_cannot_select_endpoint_or_http_headers(self):
        source = request()
        source.update(endpoint='https://evil.example/v1/chat/completions', headers={'X-Override': 'untrusted'})
        wire = ChatCompletionsClient(DEFAULT_MOCK_CONNECTION, MockChatTransport([])).build_wire_request(source)
        self.assertNotIn('endpoint', wire)
        self.assertNotIn('headers', wire)



if __name__ == '__main__':
    unittest.main()
