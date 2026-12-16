"""Capa de modelos de lenguaje para Nexi, independiente del proveedor.

Nexi trabaja con un formato neutral de conversación y herramientas; cada adaptador lo
traduce a la API de su proveedor. Proveedores soportados (`NEXI_LLM_PROVIDER`):

- `anthropic` (predeterminado): API de Anthropic con el SDK oficial.
- `openai_compatible`: cualquier servidor con el endpoint `/chat/completions` y tool calling
  en formato OpenAI (OpenAI, Azure OpenAI v1, Google Gemini, Mistral, Groq, DeepSeek,
  OpenRouter, Together, Ollama, vLLM, LM Studio, ...). Alias: `openai`, `ollama`, `vllm`,
  `lmstudio`, `openrouter`, `gemini`, `mistral`, `groq`, `deepseek`, `azure`.

Variables de entorno:
- `NEXI_LLM_PROVIDER`, `NEXI_LLM_MODEL`, `NEXI_LLM_API_KEY`, `NEXI_LLM_BASE_URL`
- `NEXI_LLM_TEMPERATURE` (`none` para no enviarla; sin definir usa 0.2 en anthropic y nada
  en openai_compatible), `NEXI_LLM_MAX_TOKENS`,
  `NEXI_LLM_MAX_TOKENS_PARAM` (`max_tokens` o `max_completion_tokens`), `NEXI_LLM_TIMEOUT`
- `NEXI_LLM_EXTRA_HEADERS`: JSON con cabeceras adicionales (por ejemplo `{"api-key": "..."}`).
- Compatibilidad: con `anthropic` se aceptan `ANTHROPIC_API_KEY` / `ANTHROPIC_MODEL`;
  con `openai_compatible`, `OPENAI_API_KEY`.

Formato neutral:
- herramientas: `{"name", "description", "parameters": <JSON Schema>}`
- mensajes:
  `{"role": "user", "content": str}`
  `{"role": "assistant", "content": str, "tool_calls": [ToolCall, ...]}`
  `{"role": "tool", "tool_call_id": str, "name": str, "content": str, "is_error": bool}`
"""

import json
import os
from dataclasses import dataclass, field

import requests


OPENAI_COMPATIBLE_ALIASES = {
    'openai', 'openai_compatible', 'openai-compatible', 'ollama', 'vllm', 'lmstudio', 'lm_studio',
    'openrouter', 'gemini', 'google', 'mistral', 'groq', 'deepseek', 'together', 'azure', 'azure_openai',
}
DEFAULT_ANTHROPIC_MODEL = 'claude-sonnet-4-20250514'
DEFAULT_OPENAI_BASE_URL = 'https://api.openai.com/v1'


class LLMConfigError(Exception):
    """The server configuration is incomplete or invalid (details only for logs)."""


class LLMError(Exception):
    """A provider call failed. `user_message` is safe to show; the message itself is for logs."""

    def __init__(self, message, user_message=None):
        super().__init__(message)
        self.user_message = user_message


@dataclass
class ToolCall:
    id: str
    name: str
    # None when the provider returned arguments that are not a JSON object.
    arguments: dict | None
    raw_arguments: str = ''


@dataclass
class LLMResponse:
    text: str
    tool_calls: list = field(default_factory=list)


@dataclass
class LLMConfig:
    provider: str
    model: str
    api_key: str | None
    base_url: str | None
    temperature: float | None
    max_tokens: int
    max_tokens_param: str
    timeout: float
    extra_headers: dict


def _env(name):
    value = os.getenv(name)
    return value.strip() if value and value.strip() else None


def load_config() -> LLMConfig:
    raw_provider = (_env('NEXI_LLM_PROVIDER') or 'anthropic').lower()
    if raw_provider == 'anthropic':
        provider = 'anthropic'
        model = _env('NEXI_LLM_MODEL') or _env('ANTHROPIC_MODEL') or DEFAULT_ANTHROPIC_MODEL
        api_key = _env('NEXI_LLM_API_KEY') or _env('ANTHROPIC_API_KEY')
        base_url = _env('NEXI_LLM_BASE_URL')
        default_temperature = '0.2'
        if not api_key:
            raise LLMConfigError('Falta NEXI_LLM_API_KEY (o ANTHROPIC_API_KEY) para el proveedor anthropic')
    elif raw_provider in OPENAI_COMPATIBLE_ALIASES:
        provider = 'openai_compatible'
        model = _env('NEXI_LLM_MODEL')
        api_key = _env('NEXI_LLM_API_KEY') or _env('OPENAI_API_KEY')
        base_url = (_env('NEXI_LLM_BASE_URL') or DEFAULT_OPENAI_BASE_URL).rstrip('/')
        default_temperature = None
        if not model:
            raise LLMConfigError('Falta NEXI_LLM_MODEL para el proveedor openai_compatible')
        if not base_url.lower().startswith(('http://', 'https://')):
            raise LLMConfigError('NEXI_LLM_BASE_URL debe empezar con http:// o https://')
        # A key is optional: local servers (Ollama, vLLM, LM Studio) usually do not need one.
    else:
        raise LLMConfigError(f'NEXI_LLM_PROVIDER desconocido: {raw_provider}')

    raw_temperature = _env('NEXI_LLM_TEMPERATURE') or default_temperature
    temperature = None
    if raw_temperature is not None and raw_temperature.lower() not in ('none', 'null', 'off'):
        try:
            temperature = float(raw_temperature)
        except ValueError:
            raise LLMConfigError('NEXI_LLM_TEMPERATURE debe ser un número')

    try:
        max_tokens = int(_env('NEXI_LLM_MAX_TOKENS') or 4096)
        timeout = float(_env('NEXI_LLM_TIMEOUT') or 60)
    except ValueError:
        raise LLMConfigError('NEXI_LLM_MAX_TOKENS y NEXI_LLM_TIMEOUT deben ser números')

    max_tokens_param = _env('NEXI_LLM_MAX_TOKENS_PARAM') or 'max_tokens'
    if max_tokens_param not in ('max_tokens', 'max_completion_tokens'):
        raise LLMConfigError('NEXI_LLM_MAX_TOKENS_PARAM debe ser max_tokens o max_completion_tokens')

    extra_headers = {}
    if _env('NEXI_LLM_EXTRA_HEADERS'):
        try:
            extra_headers = json.loads(os.environ['NEXI_LLM_EXTRA_HEADERS'])
        except ValueError:
            raise LLMConfigError('NEXI_LLM_EXTRA_HEADERS debe ser un objeto JSON')
        if not isinstance(extra_headers, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in extra_headers.items()):
            raise LLMConfigError('NEXI_LLM_EXTRA_HEADERS debe ser un objeto JSON de textos')

    return LLMConfig(provider, model, api_key, base_url, temperature, max_tokens,
                     max_tokens_param, timeout, extra_headers)


def create_provider(config: LLMConfig):
    if config.provider == 'anthropic':
        return AnthropicProvider(config)
    return OpenAICompatibleProvider(config)


def _quota_message():
    return 'El proveedor del modelo no tiene saldo o cuota disponible en este momento.'


# --------------------------------------------------------------------------------------
# Anthropic
# --------------------------------------------------------------------------------------

class AnthropicProvider:
    def __init__(self, config: LLMConfig):
        try:
            import anthropic
        except Exception as exc:
            raise LLMConfigError('El paquete anthropic no está instalado') from exc
        self.config = config
        kwargs = {'api_key': config.api_key, 'timeout': config.timeout, 'max_retries': 1}
        if config.base_url:
            kwargs['base_url'] = config.base_url
        if config.extra_headers:
            kwargs['default_headers'] = config.extra_headers
        self.client = anthropic.Anthropic(**kwargs)

    @staticmethod
    def to_messages(messages):
        out = []
        for message in messages:
            role = message['role']
            if role == 'user':
                out.append({'role': 'user', 'content': message['content']})
            elif role == 'assistant':
                calls = message.get('tool_calls') or []
                if not calls:
                    out.append({'role': 'assistant', 'content': message.get('content') or ''})
                    continue
                blocks = [{'type': 'text', 'text': message['content']}] if message.get('content') else []
                blocks += [{'type': 'tool_use', 'id': c.id, 'name': c.name,
                            'input': c.arguments if isinstance(c.arguments, dict) else {}} for c in calls]
                out.append({'role': 'assistant', 'content': blocks})
            elif role == 'tool':
                block = {'type': 'tool_result', 'tool_use_id': message['tool_call_id'], 'content': message['content']}
                if message.get('is_error'):
                    block['is_error'] = True
                previous = out[-1] if out else None
                # All results of one assistant turn go together in a single user message.
                if (previous and previous['role'] == 'user' and isinstance(previous['content'], list)
                        and all(b.get('type') == 'tool_result' for b in previous['content'])):
                    previous['content'].append(block)
                else:
                    out.append({'role': 'user', 'content': [block]})
        return out

    def complete(self, system, tools, messages, allow_tools=True):
        anthropic_tools = [
            {'name': t['name'], 'description': t['description'], 'input_schema': t['parameters']}
            for t in tools
        ]
        if anthropic_tools:
            # System prompt and tool list are stable: let Anthropic cache them.
            anthropic_tools[-1]['cache_control'] = {'type': 'ephemeral'}
        kwargs = {
            'model': self.config.model,
            'max_tokens': self.config.max_tokens,
            'system': [{'type': 'text', 'text': system, 'cache_control': {'type': 'ephemeral'}}],
            'messages': self.to_messages(messages),
        }
        if anthropic_tools:
            kwargs['tools'] = anthropic_tools
            if not allow_tools:
                kwargs['tool_choice'] = {'type': 'none'}
        if self.config.temperature is not None:
            kwargs['temperature'] = self.config.temperature

        try:
            response = self.client.messages.create(**kwargs)
        except Exception as exc:
            lowered = str(exc).lower()
            quota = 'credit balance is too low' in lowered or 'purchase credits' in lowered
            raise LLMError(f'Anthropic: {exc}', _quota_message() if quota else None) from exc

        text = '\n'.join(b.text for b in response.content if b.type == 'text' and b.text)
        calls = [
            ToolCall(id=b.id, name=b.name, arguments=b.input if isinstance(b.input, dict) else None)
            for b in response.content if b.type == 'tool_use'
        ]
        return LLMResponse(text=text, tool_calls=calls)


# --------------------------------------------------------------------------------------
# OpenAI-compatible (/chat/completions)
# --------------------------------------------------------------------------------------

class OpenAICompatibleProvider:
    def __init__(self, config: LLMConfig):
        self.config = config
        self.url = f"{config.base_url}/chat/completions"

    @staticmethod
    def to_messages(system, messages):
        out = [{'role': 'system', 'content': system}]
        for message in messages:
            role = message['role']
            if role == 'user':
                out.append({'role': 'user', 'content': message['content']})
            elif role == 'assistant':
                calls = message.get('tool_calls') or []
                item = {'role': 'assistant', 'content': message.get('content') or ('' if not calls else None)}
                if calls:
                    item['tool_calls'] = [{
                        'id': c.id,
                        'type': 'function',
                        'function': {
                            'name': c.name,
                            'arguments': c.raw_arguments or json.dumps(c.arguments or {}, ensure_ascii=False),
                        },
                    } for c in calls]
                out.append(item)
            elif role == 'tool':
                content = message['content']
                if message.get('is_error'):
                    content = f'ERROR: {content}'
                out.append({'role': 'tool', 'tool_call_id': message['tool_call_id'], 'content': content})
        return out

    @staticmethod
    def _parse_arguments(raw):
        if isinstance(raw, dict):
            return raw, json.dumps(raw, ensure_ascii=False)
        text = raw if isinstance(raw, str) else ''
        if not text.strip():
            return {}, '{}'
        try:
            value = json.loads(text)
        except ValueError:
            return None, text
        return (value if isinstance(value, dict) else None), text

    @staticmethod
    def _content_text(content):
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return '\n'.join(part.get('text', '') for part in content
                             if isinstance(part, dict) and part.get('type') in ('text', 'output_text'))
        return ''

    def complete(self, system, tools, messages, allow_tools=True):
        payload = {
            'model': self.config.model,
            'messages': self.to_messages(system, messages),
            self.config.max_tokens_param: self.config.max_tokens,
        }
        if tools:
            payload['tools'] = [
                {'type': 'function', 'function': {
                    'name': t['name'], 'description': t['description'], 'parameters': t['parameters'],
                }} for t in tools
            ]
            payload['tool_choice'] = 'auto' if allow_tools else 'none'
        if self.config.temperature is not None:
            payload['temperature'] = self.config.temperature

        headers = {'Content-Type': 'application/json', **self.config.extra_headers}
        if self.config.api_key:
            headers['Authorization'] = f'Bearer {self.config.api_key}'

        try:
            response = requests.post(self.url, json=payload, headers=headers, timeout=self.config.timeout)
        except requests.RequestException as exc:
            raise LLMError(f'openai_compatible: error de conexión: {exc}') from exc

        if response.status_code >= 400:
            detail, code = response.text[:500], ''
            try:
                error = response.json().get('error') or {}
                if isinstance(error, dict):
                    detail = error.get('message') or detail
                    code = str(error.get('code') or error.get('type') or '')
                elif isinstance(error, str):
                    detail = error
            except ValueError:
                pass
            quota = response.status_code == 402 or 'insufficient_quota' in code or 'quota' in detail.lower()
            raise LLMError(f'openai_compatible: HTTP {response.status_code} {code}: {detail}',
                           _quota_message() if quota else None)

        try:
            message = response.json()['choices'][0]['message']
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError(f'openai_compatible: respuesta inesperada: {response.text[:500]}') from exc

        calls = []
        for index, call in enumerate(message.get('tool_calls') or []):
            function = call.get('function') or {}
            arguments, raw = self._parse_arguments(function.get('arguments'))
            calls.append(ToolCall(
                id=str(call.get('id') or f'call_{index}'),
                name=str(function.get('name') or ''),
                arguments=arguments,
                raw_arguments=raw,
            ))
        return LLMResponse(text=self._content_text(message.get('content')), tool_calls=calls)
