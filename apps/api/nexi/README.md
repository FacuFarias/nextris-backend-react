# Nexi

`NEXI_DIRECTIVES.md` contiene las directivas vigentes del asistente y se distribuye con el backend. `apps/api/nexi.py` lo carga de forma predeterminada. Para usar otro archivo, definir `NEXI_DIRECTIVES_PATH` con su ruta absoluta. Si falta el archivo, se usa el texto de respaldo definido en el módulo.

## Acceso

- Solo el rol **Sysadmin**, el único con el permiso global `*`. Ningún otro rol accede, aunque tenga permisos asignados; el permiso `tabs.nexi.view` no habilita Nexi.
- Los pacientes y los tokens del visor (`token_use`) se rechazan siempre.
- El alcance de datos es el mismo que el de la lista de trabajo: no hay filtro por ubicación.
- La herramienta `get_agenda` solo está disponible si el módulo `appointments` no está deshabilitado.
- Si `nexi` figura en `NEXTRIS_DISABLED_MODULES`, todas las rutas `/api/nexi/*` responden 404.

## Modelo de lenguaje

Nexi no depende de un proveedor. La capa `apps/api/nexi_llm.py` traduce un formato neutral de conversación y herramientas a cada API. Se configura con variables de entorno en el `.env` del backend; después hay que reiniciar el servicio.

| Variable | Uso |
|---|---|
| `NEXI_LLM_PROVIDER` | `anthropic` (predeterminado) u `openai_compatible`. También se aceptan como alias `openai`, `ollama`, `vllm`, `lmstudio`, `openrouter`, `gemini`, `mistral`, `groq`, `deepseek`, `together` y `azure`. |
| `NEXI_LLM_MODEL` | Nombre del modelo. Obligatorio con `openai_compatible`. |
| `NEXI_LLM_API_KEY` | Clave del proveedor. Opcional para servidores locales. |
| `NEXI_LLM_BASE_URL` | URL base de la API. Con `openai_compatible` el valor predeterminado es `https://api.openai.com/v1`. |
| `NEXI_LLM_TEMPERATURE` | Sin definir: 0.2 en `anthropic` y nada en `openai_compatible`. `none` para no enviarla, porque algunos modelos de razonamiento la rechazan. |
| `NEXI_LLM_MAX_TOKENS` | Máximo de tokens por respuesta. Predeterminado: 4096. |
| `NEXI_LLM_MAX_TOKENS_PARAM` | `max_tokens` (predeterminado) o `max_completion_tokens`, que piden los modelos nuevos de OpenAI. |
| `NEXI_LLM_TIMEOUT` | Segundos por llamada. Predeterminado: 60. |
| `NEXI_LLM_EXTRA_HEADERS` | JSON con cabeceras extra, por ejemplo `{"api-key": "..."}`. |

Por compatibilidad, con `anthropic` siguen funcionando `ANTHROPIC_API_KEY` y `ANTHROPIC_MODEL`, y con `openai_compatible` funciona `OPENAI_API_KEY`.

El modelo tiene que soportar *tool calling* (llamadas a funciones). Ejemplos:

```bash
# Anthropic (configuración anterior; no requiere cambios)
ANTHROPIC_API_KEY=...
ANTHROPIC_MODEL=claude-sonnet-4-20250514

# OpenAI
NEXI_LLM_PROVIDER=openai
NEXI_LLM_MODEL=<modelo>
NEXI_LLM_API_KEY=...
NEXI_LLM_MAX_TOKENS_PARAM=max_completion_tokens

# Google Gemini (endpoint compatible con OpenAI)
NEXI_LLM_PROVIDER=gemini
NEXI_LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
NEXI_LLM_MODEL=<modelo>
NEXI_LLM_API_KEY=...

# Modelo local con Ollama: los datos de pacientes no salen del servidor
NEXI_LLM_PROVIDER=ollama
NEXI_LLM_BASE_URL=http://localhost:11434/v1
NEXI_LLM_MODEL=<modelo con soporte de tools>
```

Con un modelo local (Ollama, vLLM o LM Studio) los datos de pacientes no se envían a terceros.

## Chat (`POST /api/nexi/chat`)

Request: `{"message": "...", "conversation_id": "<opcional>"}`. El historial se guarda en el servidor (`nextris.nexi_conversation` / `nextris.nexi_message`); el cliente no lo envía.

Response: `{"success": true, "conversation_id": "...", "reply": "...", "actions": [{"ref", "exam_guid", "label", "report", "images"}], "model": "..."}`.

Los botones del frontend se arman solo desde `actions`, que contiene exclusivamente exámenes devueltos por las herramientas en ese mismo turno. Las URLs que pudiera escribir el modelo no se convierten en enlaces.

## Límites

- Mensaje: 4000 caracteres. Historial enviado al modelo: últimos 20 mensajes.
- 20 mensajes cada 5 minutos por usuario. El contador vive en memoria de cada worker de gunicorn, así que con 2 workers el límite efectivo puede llegar al doble.
- Hasta 5 rondas de herramientas por mensaje.

## Auditoría

Cada consulta de datos queda en `nextris.nexi_audit` (usuario, conversación, herramienta, parámetros, pacientes y exámenes devueltos).

Las conversaciones contienen datos de pacientes y no tienen borrado automático. Definí una política de retención acorde a la Ley 25.326, por ejemplo con un job que borre las filas de `nexi_conversation` más viejas que N días; los mensajes se borran en cascada.

## Tests

```bash
python -m unittest tests.test_nexi_api tests.test_nexi_llm
```

Son tests aislados: no usan la base de datos ni llaman a ningún proveedor.
