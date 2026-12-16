# Consulta de informes en Clínica Parque (sin PDFs)

`GET /api/reports/<exam_uuid>/view` requiere JWT y consulta siempre Clínica Parque,
incluso si el informe fue redactado, guardado y firmado en NextRIS. Devuelve
`data.source = infoparque` y `data.report` para el visor de solo lectura. Nunca
elige el contenido local como alternativa.

Se consulta el historial de InfoParque usando `datapatient.patientid` (entero
positivo). La apertura automática busca primero una coincidencia única con el número de
acceso completo del estudio y después una coincidencia única de modalidad y fecha.
No se exige que el paciente sea de tipo F ni que el informe provenga de
la API de Clínica Parque. Un identificador local NR sin correspondencia externa
no permite consultar un informe: se informa el error sin sustituirlo.

La lista de trabajo, el historial, distribución y los accesos desde el redactor
usan el lector externo. El portal conserva la verificación de pertenencia del
estudio y devuelve el mismo informe externo. Los textos, profesionales, fecha y
apéndices provienen de Clínica Parque; no se copian a `tbreport`.

NextRIS ya no genera PDFs. Las URLs históricas `/api/reports/<exam_id>/pdf`,
`/api/pdfs/by-exam/<exam_id>`, `/verpdf/<exam_id>`, la vista de distribución y el
reporte del Case Link abren un lector HTML con el informe externo. El parámetro
`download` no produce un archivo ni un adjunto. El generador antiguo y el servicio
PDF se retiraron; sus funciones de compatibilidad rechazan la generación.
Las rutas históricas de la API requieren el JWT de acceso del personal en
`Authorization: Bearer <access_token>`. Un enlace directo en el navegador no envía
ese encabezado. El portal de pacientes consulta el informe por su ruta autenticada.

Las funciones de redacción, guardado, firma, desfirma y envío a InfoParque se
conservan. Los envíos por correo y WhatsApp consultan el informe externo y envían
su texto y apéndices, sin adjuntar PDFs. Los accesos compartidos conservan sus
controles de autorización y vencimiento.

Las lecturas del personal requieren finalización local; el portal consulta la
disponibilidad externa aunque el estado local siga pendiente. Los estudios
cancelados no tienen informe disponible.
Los fallos externos devuelven 502; un informe ausente/vacío devuelve 404; múltiples
informes sin una asociación única devuelven alternativas para elegir. No se buscan
coincidencias parciales del accession.

## Orden de resolución

1. **Accession exacto:** si identifica un único informe, tiene prioridad sobre
   modalidad/fecha. Un informe exacto vacío no se sustituye por otro.
2. **Modalidad y fecha:** si falta una asociación única por accession, se compara
   la modalidad y el mismo día calendario. Una única coincidencia se abre
   automáticamente y devuelve `match_method = modality_date`.
3. **Selección por ID:** si hay varias coincidencias de modalidad/fecha, el portal
   muestra los candidatos más relacionados. Si no hay ninguna, busca candidatos
   similares al estudio seleccionado, sin devolver todo el historial. Si queda
   un solo candidato visible, lo abre directamente por ID; con varios, muestra
   el selector.

La fecha del estudio se toma del PACS (`public.study.study_date`); si falta, se
usa la fecha de `tbexamination.createdon`. No se utiliza la fecha de firma local
ni un intervalo aproximado de días. La modalidad se obtiene de las series PACS;
se omiten SR/PR/KO/SEG/DOC y se exige una modalidad diagnóstica única. Cuando no
hay modalidad PACS se usa `ismodality.externalcode` del examen. Un PACS con varias
modalidades no se reduce a una serie arbitraria. Se normalizan RMN/MRI a MR y
TAC/TC a CT, manteniendo CR, DX y XA distintos.

La segunda búsqueda conserva el alcance del mismo paciente. Si el accession
corresponde a varios informes, modalidad/fecha refina únicamente ese conjunto.
Los duplicados contradictorios y los informes vacíos no se abren ni se descartan
para convertir artificialmente una búsqueda ambigua en única. Se mantienen los
controles de visibilidad del portal también en la segunda opción.

## Alternativa por ID de informe en el portal

Cuando las dos primeras búsquedas no identifican un informe único, el portal
ofrece **Informes similares en Clínica Parque**, como tercera opción.
Se ofrecen hasta cinco candidatos del paciente, priorizando el mismo día y la
similitud del procedimiento. Se contemplan mayúsculas, acentos y títulos PACS
abreviados como `COLANGIO` frente a `Colangiografía digital`. Dentro de los
candidatos de la fecha seleccionada, los de procedimiento similar desplazan a
los que solo comparten modalidad. Si no hay candidatos relacionados ese día,
se buscan procedimientos similares con hasta tres días de diferencia. Compartir
modalidad en otra fecha no basta para incluir un informe.

Si falta la fecha local, solo se ofrecen coincidencias fuertes de procedimiento
y modalidad compatible, limitadas igualmente a cinco. Si faltan criterios
suficientes o todo el historial es ajeno al estudio, se muestra una lista vacía.
No se sustituye esa ausencia por el historial completo. Las sugerencias indican
`similarity_reasons` (misma fecha, procedimiento similar, misma modalidad o fecha
cercana) para que el paciente pueda revisar el motivo antes de elegir.
La respuesta de error contiene `alternatives` con metadatos (ID, fecha, estudio,
profesionales, modalidad, accession y motivos de similitud), sin textos ni apéndices. Solo se ofrecen
informes con contenido. Con varios candidatos, el paciente puede buscar y elegir
uno. Si `alternatives` contiene un único candidato visible, el frontend consulta
automáticamente su `external_report_id` y abre el documento sin mostrar el selector.
Esta apertura adicional se intenta una sola vez y vuelve a validar pertenencia,
visibilidad y disponibilidad en el backend. Si falla, se muestra el error sin
reintentos automáticos repetidos ni sustitución por otro informe.

La elección consulta de nuevo:

```
GET /api/patient-portal/examinations/<exam_id>/report?external_report_id=<id_informe>
```

Se conserva el ID externo completo, incluidos ceros iniciales. Primero se valida
la pertenencia, visibilidad y estado del estudio local. Después se consulta el
historial del paciente verificado y se exige ese ID exacto y único. Un ID ajeno,
ausente, contradictorio o sin texto no se sustituye por otro informe. El selector
y la lectura explícita excluyen los informes de estudios conocidos como ocultos
o cancelados. Si existen estudios restringidos, solo se ofrecen alternativas con
accession conocido de un estudio local visible, evitando que un accession externo
ausente o diferente permita saltar la restricción. No se deduce visibilidad por fecha.

El documento elegido usa la descripción, el accession y la fecha del informe
externo, sin reutilizar la fecha del estudio desde el que se abrió el selector.
Si no tiene accession, muestra su número de informe. La elección permite leer e
imprimir ese informe del historial; no crea una vinculación persistente ni cambia
el estudio local, sus imágenes o los envíos. Un fallo de Clínica Parque sigue
mostrándose como error externo, sin recurrir a contenido local.

La consulta usa `INFOPARQUE_BASE_URL` y `INFOPARQUE_TOKEN`, con el timeout de 10
segundos del cliente existente. El frontend espera hasta 20 segundos. Las
respuestas de lectura no se almacenan en caché HTTP.

El portal incorpora un [documento imprimible con membrete y firmas](PATIENT_REPORT_VIEW.md).
Guardar como PDF usa el diálogo del navegador; el servidor continúa sin generar PDFs.

El visor de informes previos muestra firma y sello consultando ambos catálogos:
usuarios de NextRIS y **Configuración → Usuarios / Personal → CP - Otros médicos**.
Los profesionales sin usuario se administran como parte de la
[integración Clínica Parque](CLINICAPARQUE_API.md#cp---otros-médicos-profesionales-sin-usuario).
La ausencia o ambigüedad de firma no impide leer el informe externo.

Pruebas sin red ni arranque de la aplicación:

```bash
venv/bin/python tests/test_report_view_service.py
venv/bin/python tests/test_infoparque_contract.py
```

Prueba de interfaz con datos sintéticos y todas las llamadas API interceptadas:

```bash
node tests/report-view-ui.cjs  # desde nextris-front-react, con Vite en :5173
node tests/patient-report-fallback-ui.cjs
```
