# Ajustes de seguridad de la API NextRIS

**URL base** `https://clinicacp.ddns.net:3001`

## Qué cambiar al llamar a la API

Enviá el encabezado `Authorization: Bearer <token>` con la credencial que corresponde a cada ruta.

| Rutas | Token que debe enviar el cliente |
|---|---|
| `POST /api/external/receive-study` | `EXTERNAL_API_TOKEN`. Si Clínica Parque usa esta ruta, NextRIS le proporciona el token. |
| `GET /api/external/logs` y `GET /api/external/logs/{request_id}` | El mismo `EXTERNAL_API_TOKEN` |

Ejemplo de consulta con el token de integración.

```http
GET /api/external/logs?date_from=2099-01-01&per_page=1 HTTP/1.1
Host: clinicacp.ddns.net:3001
Authorization: Bearer <EXTERNAL_API_TOKEN>
```

- Para `receive-study`, conservá el JSON y `Content-Type: application/json`. Un alta exitosa devuelve `201`.
- La consulta de logs del ejemplo devuelve `200` con el token válido y `401` si falta o es incorrecto. Guardá el token de integración en el servidor y usá HTTPS.

## Tokens pendientes de rotación

| Token | Qué debe hacer cada equipo |
|---|---|
| `INFOPARQUE_TOKEN` · NextRIS → InfoParque | InfoParque emite un token nuevo. NextRIS lo configura y prueba la consulta y el envío de informes. InfoParque revoca el anterior después de la validación. |
| `CLINICAPARQUE_TOKEN` · Clínica Parque → NextRIS | NextRIS genera y comparte el nuevo token por un canal seguro. Clínica Parque actualiza el encabezado Bearer en sus llamadas a las rutas protegidas de `/api/clinicaparque/`. NextRIS retira el valor fijo de respaldo y verifica que el token anterior reciba `401`. |

Coordinen el horario del cambio antes de reemplazar los tokens. `EXTERNAL_API_TOKEN` es una credencial separada para `/api/external/`.
