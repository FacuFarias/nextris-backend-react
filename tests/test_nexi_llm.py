"""Isolated tests for the provider-neutral LLM layer of Nexi (no network calls).

Run: python -m unittest tests.test_nexi_llm
"""
import importlib.util
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import requests

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('nexi_llm_subject', ROOT / 'apps/api/nexi_llm.py')
llm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(llm)

TOOLS = [{'name': 'search_patients', 'description': 'Busca pacientes',
          'parameters': {'type': 'object', 'properties': {'query': {'type': 'string'}},
                         'required': ['query'], 'additionalProperties': False}}]

CONVERSATION = [
    {'role': 'user', 'content': 'estudios de Diaz'},
    {'role': 'assistant', 'content': 'Busco.', 'tool_calls': [
        llm.ToolCall('c1', 'search_patients', {'query': 'Diaz'}),
        llm.ToolCall('c2', 'search_patients', {'query': 'Díaz'}),
    ]},
    {'role': 'tool', 'tool_call_id': 'c1', 'name': 'search_patients', 'content': '{"count": 1}', 'is_error': False},
    {'role': 'tool', 'tool_call_id': 'c2', 'name': 'search_patients', 'content': 'sin datos', 'is_error': True},
]

CLEAN_ENV = {k: '' for k in (
    'NEXI_LLM_PROVIDER', 'NEXI_LLM_MODEL', 'NEXI_LLM_API_KEY', 'NEXI_LLM_BASE_URL', 'NEXI_LLM_TEMPERATURE',
    'NEXI_LLM_MAX_TOKENS', 'NEXI_LLM_MAX_TOKENS_PARAM', 'NEXI_LLM_TIMEOUT', 'NEXI_LLM_EXTRA_HEADERS',
    'ANTHROPIC_API_KEY', 'ANTHROPIC_MODEL', 'OPENAI_API_KEY')}


def env(**values):
    merged = dict(CLEAN_ENV)
    merged.update(values)
    return patch.dict('os.environ', merged)


def config(**overrides):
    base = dict(provider='openai_compatible', model='m', api_key='k', base_url='http://llm.local/v1',
                temperature=None, max_tokens=100, max_tokens_param='max_tokens', timeout=5, extra_headers={})
    base.update(overrides)
    return llm.LLMConfig(**base)


class FakeHTTPResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body) if not isinstance(body, str) else body

    def json(self):
        if isinstance(self._body, str):
            raise ValueError('not json')
        return self._body


class ConfigTest(unittest.TestCase):
    def test_default_is_anthropic_with_legacy_variables(self):
        with env(ANTHROPIC_API_KEY='a-key', ANTHROPIC_MODEL='legacy-model'):
            cfg = llm.load_config()
        self.assertEqual((cfg.provider, cfg.model, cfg.api_key, cfg.temperature), ('anthropic', 'legacy-model', 'a-key', 0.2))

    def test_anthropic_requires_a_key(self):
        with env(), self.assertRaises(llm.LLMConfigError):
            llm.load_config()

    def test_openai_compatible_requires_model_and_allows_keyless_local_servers(self):
        with env(NEXI_LLM_PROVIDER='ollama'), self.assertRaises(llm.LLMConfigError):
            llm.load_config()
        with env(NEXI_LLM_PROVIDER='ollama', NEXI_LLM_MODEL='qwen2.5:14b', NEXI_LLM_BASE_URL='http://localhost:11434/v1/'):
            cfg = llm.load_config()
        self.assertEqual((cfg.provider, cfg.base_url, cfg.api_key, cfg.temperature),
                         ('openai_compatible', 'http://localhost:11434/v1', None, None))
        with env(NEXI_LLM_PROVIDER='openai', NEXI_LLM_MODEL='gpt-x'):
            self.assertEqual(llm.load_config().base_url, llm.DEFAULT_OPENAI_BASE_URL)

    def test_invalid_values_are_rejected(self):
        for values in ({'NEXI_LLM_PROVIDER': 'unknown'},
                       {'NEXI_LLM_PROVIDER': 'openai', 'NEXI_LLM_MODEL': 'm', 'NEXI_LLM_BASE_URL': 'file:///etc'},
                       {'NEXI_LLM_PROVIDER': 'openai', 'NEXI_LLM_MODEL': 'm', 'NEXI_LLM_EXTRA_HEADERS': '[1]'},
                       {'NEXI_LLM_PROVIDER': 'openai', 'NEXI_LLM_MODEL': 'm', 'NEXI_LLM_MAX_TOKENS_PARAM': 'x'},
                       {'NEXI_LLM_PROVIDER': 'openai', 'NEXI_LLM_MODEL': 'm', 'NEXI_LLM_TEMPERATURE': 'hot'}):
            with self.subTest(values=values), env(**values), self.assertRaises(llm.LLMConfigError):
                llm.load_config()

    def test_temperature_can_be_disabled_and_headers_parsed(self):
        with env(ANTHROPIC_API_KEY='k', NEXI_LLM_TEMPERATURE='none', NEXI_LLM_EXTRA_HEADERS='{"x-a": "1"}'):
            cfg = llm.load_config()
        self.assertIsNone(cfg.temperature)
        self.assertEqual(cfg.extra_headers, {'x-a': '1'})


class OpenAICompatibleTest(unittest.TestCase):
    def call(self, response, allow_tools=True, **cfg):
        provider = llm.OpenAICompatibleProvider(config(**cfg))
        with patch.object(llm.requests, 'post', return_value=response) as post:
            result = provider.complete('directivas', TOOLS, CONVERSATION, allow_tools=allow_tools)
        return result, post.call_args

    def test_request_shape(self):
        ok = FakeHTTPResponse(200, {'choices': [{'message': {'content': 'listo'}}]})
        result, call = self.call(ok, max_tokens_param='max_completion_tokens', temperature=0.1,
                                 extra_headers={'x-extra': 'v'})
        self.assertEqual(result.text, 'listo')
        self.assertEqual(call.args[0], 'http://llm.local/v1/chat/completions')
        payload, headers = call.kwargs['json'], call.kwargs['headers']
        self.assertEqual(headers['Authorization'], 'Bearer k')
        self.assertEqual(headers['x-extra'], 'v')
        self.assertEqual(payload['max_completion_tokens'], 100)
        self.assertEqual(payload['temperature'], 0.1)
        self.assertEqual(payload['tool_choice'], 'auto')
        self.assertEqual(payload['tools'][0], {'type': 'function', 'function': {
            'name': 'search_patients', 'description': 'Busca pacientes', 'parameters': TOOLS[0]['parameters']}})
        messages = payload['messages']
        self.assertEqual(messages[0], {'role': 'system', 'content': 'directivas'})
        self.assertEqual(messages[2]['tool_calls'][0]['function'],
                         {'name': 'search_patients', 'arguments': '{"query": "Diaz"}'})
        self.assertEqual(messages[3], {'role': 'tool', 'tool_call_id': 'c1', 'content': '{"count": 1}'})
        self.assertEqual(messages[4]['content'], 'ERROR: sin datos')

    def test_final_round_disables_tools_and_omits_empty_settings(self):
        ok = FakeHTTPResponse(200, {'choices': [{'message': {'content': 'x'}}]})
        _, call = self.call(ok, allow_tools=False, api_key=None)
        self.assertEqual(call.kwargs['json']['tool_choice'], 'none')
        self.assertNotIn('temperature', call.kwargs['json'])
        self.assertNotIn('Authorization', call.kwargs['headers'])

    def test_parses_tool_calls_from_different_servers(self):
        body = {'choices': [{'message': {'content': None, 'tool_calls': [
            {'id': 'a', 'type': 'function', 'function': {'name': 'search_patients', 'arguments': '{"query": "x"}'}},
            {'type': 'function', 'function': {'name': 'search_patients', 'arguments': {'query': 'y'}}},
            {'id': 'c', 'type': 'function', 'function': {'name': 'search_patients', 'arguments': '{bad'}},
            {'id': 'd', 'type': 'function', 'function': {'name': 'search_patients', 'arguments': '[1]'}},
        ]}}]}
        result, _ = self.call(FakeHTTPResponse(200, body))
        self.assertEqual(result.text, '')
        self.assertEqual([c.id for c in result.tool_calls], ['a', 'call_1', 'c', 'd'])
        self.assertEqual([c.arguments for c in result.tool_calls], [{'query': 'x'}, {'query': 'y'}, None, None])

    def test_content_parts_are_joined(self):
        body = {'choices': [{'message': {'content': [{'type': 'text', 'text': 'a'}, {'type': 'text', 'text': 'b'}]}}]}
        result, _ = self.call(FakeHTTPResponse(200, body))
        self.assertEqual(result.text, 'a\nb')

    def test_errors(self):
        quota = FakeHTTPResponse(429, {'error': {'message': 'You exceeded your quota', 'code': 'insufficient_quota'}})
        with self.assertRaises(llm.LLMError) as ctx:
            self.call(quota)
        self.assertIsNotNone(ctx.exception.user_message)
        with self.assertRaises(llm.LLMError) as ctx:
            self.call(FakeHTTPResponse(500, 'upstream exploded'))
        self.assertIsNone(ctx.exception.user_message)
        with self.assertRaises(llm.LLMError):
            self.call(FakeHTTPResponse(200, {'unexpected': True}))
        provider = llm.OpenAICompatibleProvider(config())
        with patch.object(llm.requests, 'post', side_effect=requests.ConnectionError('refused')), \
                self.assertRaises(llm.LLMError):
            provider.complete('s', TOOLS, CONVERSATION)


class FakeBlock:
    def __init__(self, type, **kw):
        self.type = type
        self.__dict__.update(kw)


class FakeAnthropicClient:
    last_kwargs = None
    init_kwargs = None
    response = None
    error = None

    def __init__(self, **kwargs):
        FakeAnthropicClient.init_kwargs = kwargs
        self.messages = self

    def create(self, **kwargs):
        FakeAnthropicClient.last_kwargs = kwargs
        if FakeAnthropicClient.error:
            raise FakeAnthropicClient.error
        return FakeAnthropicClient.response


class AnthropicTest(unittest.TestCase):
    def setUp(self):
        FakeAnthropicClient.error = None
        FakeAnthropicClient.response = type('R', (), {'content': [
            FakeBlock('text', text='Busco'),
            FakeBlock('tool_use', id='t9', name='search_patients', input={'query': 'z'}),
        ]})()
        self.patch = patch('anthropic.Anthropic', FakeAnthropicClient)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_request_shape_and_parsing(self):
        provider = llm.AnthropicProvider(config(provider='anthropic', base_url=None, temperature=0.2))
        result = provider.complete('directivas', TOOLS, CONVERSATION, allow_tools=False)
        kwargs = FakeAnthropicClient.last_kwargs
        self.assertNotIn('base_url', FakeAnthropicClient.init_kwargs)
        self.assertEqual(kwargs['system'][0]['text'], 'directivas')
        self.assertEqual(kwargs['tools'][0]['input_schema'], TOOLS[0]['parameters'])
        self.assertEqual(kwargs['tools'][-1]['cache_control'], {'type': 'ephemeral'})
        self.assertEqual(kwargs['tool_choice'], {'type': 'none'})
        self.assertEqual(kwargs['temperature'], 0.2)
        messages = kwargs['messages']
        self.assertEqual([m['role'] for m in messages], ['user', 'assistant', 'user'])
        self.assertEqual([b['type'] for b in messages[1]['content']], ['text', 'tool_use', 'tool_use'])
        # Results of one assistant turn are grouped into a single user message.
        self.assertEqual([b['tool_use_id'] for b in messages[2]['content']], ['c1', 'c2'])
        self.assertTrue(messages[2]['content'][1]['is_error'])
        self.assertEqual(result.text, 'Busco')
        self.assertEqual([(c.id, c.arguments) for c in result.tool_calls], [('t9', {'query': 'z'})])

    def test_temperature_is_optional(self):
        provider = llm.AnthropicProvider(config(provider='anthropic', temperature=None))
        provider.complete('s', TOOLS, [{'role': 'user', 'content': 'hola'}])
        self.assertNotIn('temperature', FakeAnthropicClient.last_kwargs)
        self.assertNotIn('tool_choice', FakeAnthropicClient.last_kwargs)
        self.assertEqual(FakeAnthropicClient.last_kwargs['messages'], [{'role': 'user', 'content': 'hola'}])

    def test_errors_are_wrapped(self):
        FakeAnthropicClient.error = RuntimeError('Your credit balance is too low')
        provider = llm.AnthropicProvider(config(provider='anthropic'))
        with self.assertRaises(llm.LLMError) as ctx:
            provider.complete('s', TOOLS, [{'role': 'user', 'content': 'hola'}])
        self.assertIsNotNone(ctx.exception.user_message)


if __name__ == '__main__':
    unittest.main()
