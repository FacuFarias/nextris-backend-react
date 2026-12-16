# Documento de informes en el portal de pacientes

En **Mis estudios → Reporte**, el paciente abre un documento de solo lectura con
el contenido actual de Clínica Parque, encabezado institucional, firmas y pie
de contacto. **Imprimir / Guardar como PDF** abre el diálogo del navegador con
formato A4. No se generan ni guardan PDFs en el backend.

## Datos y autorización

`GET /api/patient-portal/examinations/<exam_id>/report` requiere el JWT del
paciente. Antes de consultar InfoParque verifica pertenencia, visibilidad y que
el estudio no esté cancelado. El estado local `isreported` no bloquea la consulta:
la disponibilidad la determina el informe devuelto por Clínica Parque.
Un estudio ajeno, oculto o cancelado devuelve 404 sin consultar al receptor.

El orden de apertura es: **accession exacto → modalidad y fecha únicas → selección
por ID**. Si la segunda búsqueda encuentra un único informe de la misma modalidad
y fecha del estudio, lo abre automáticamente. Si hay varios o no hay coincidencia,
se muestran hasta cinco opciones similares por fecha, procedimiento y modalidad.
Se prioriza el mismo día y, si no hay candidatos, procedimientos semejantes con
hasta tres días de diferencia. Si no hay informes relacionados, se informa sin
mostrar el historial completo. Si queda una sola sugerencia visible, se abre
directamente por ID. Con varias, se mantiene la elección en el selector.
La selección usa `external_report_id=<id_informe>`
en el mismo endpoint y vuelve a comprobar pertenencia y visibilidad. La apertura
del ID elegido exige su coincidencia exacta dentro del
historial de ese paciente. Los informes ocultos/cancelados se
excluyen también de esta alternativa; ver [reglas de lectura por ID](REPORT_VIEW_FALLBACK.md#alternativa-por-id-de-informe-en-el-portal).

La consulta por ID muestra los datos del informe seleccionado. No reutiliza la
fecha local de otro estudio y, si falta accession, muestra el número de informe.
La selección no cambia la asociación ni las imágenes del estudio local.

La respuesta mantiene `data.source = infoparque` y `data.report` sin modificar.
Agrega `data.document` con:

- `patient`: nombre, identificador y documento del paciente.
- `study`: descripción, número de acceso y fecha del estudio.
- `institution`: nombre, logo, dirección, teléfono y correo de la sede.
- `signatures`: profesional externo, disponibilidad, imagen, aclaración y matrícula.

La sede se obtiene de `tbexamination.location_id`, o de la sede del equipo si
el estudio no tiene una asignada. Nunca se selecciona una sede arbitraria.
Los datos ausentes se omiten y el encabezado usa “Informe médico” si falta nombre
institucional. Los logos y firmas se entregan como imágenes PNG embebidas;
no se exponen rutas locales ni credenciales externas. La respuesta usa `no-store`.

## Asociación de firmas

La búsqueda incluye también el catálogo **CP - Otros médicos**, cuyos registros
no tienen usuario. Se cuentan los homónimos entre ambos catálogos. Si el receptor
entrega `rad_id`/`rad_id2`, se exige coincidencia única por identificador antes de
considerar nombres; un ID inválido o desconocido queda sin firma. El contrato
actual no entrega esos IDs, por lo que sigue aplicándose la asociación por nombre
descrita a continuación. Ver [integración Clínica Parque](CLINICAPARQUE_API.md#cp---otros-médicos-profesionales-sin-usuario).

Para cada `profesional` y `profesional2` del informe externo se exige una única
coincidencia con el nombre completo (`name surname`), el formato `surname, name`
cuando ambos campos están completos, o `aclaracion_firma` de NextRIS.
Se ignoran mayúsculas y espacios repetidos; no se hacen búsquedas aproximadas ni
se eliminan títulos, acentos o puntuación. Se cuentan también los homónimos sin
firma habilitada, evitando seleccionar otro usuario por descarte.

La imagen requiere `firma_habilitada=true` y un archivo válido bajo
`media/firmas`. Sin asociación única, con firma deshabilitada o archivo ausente
se mantiene el nombre externo y aparece **Firma no disponible**. Esto permite
seguir leyendo e imprimiendo. La asociación por nombre responde al contrato
actual de lectura, que no entrega un identificador del profesional.

El bloque de firma muestra las imágenes, el nombre y la aclaración del profesional;
la matrícula no se agrega como texto en pantalla ni en la impresión.

Los textos y apéndices se sanitizan y no se sustituyen por contenido local si
Clínica Parque falla. La impresión utiliza el mismo documento en un iframe
aislado, espera imágenes y fuentes, y excluye controles y navegación. Encabezado
y pie aparecen al principio y al final del documento, respectivamente.

## Verificación

Backend, sin red ni arranque de la aplicación:

```bash
venv/bin/python tests/test_patient_report_document.py
venv/bin/python tests/test_report_view_service.py
venv/bin/python tests/test_infoparque_contract.py
```

Frontend, con Vite en `:5173` y Chromium/dependencias de Playwright disponibles.
Todas las API se interceptan con datos sintéticos:

```bash
npm run typecheck
node tests/patient-report-ui.cjs
node tests/report-view-ui.cjs
node tests/patient-report-fallback-ui.cjs
```
