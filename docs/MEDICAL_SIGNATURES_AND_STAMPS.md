# Firmas y sellos de médicos

Las columnas `firma_digital` y `sello_digital` de `nextris.tbuser_medical_data`
guardan nombres de archivos relativos a `media/firmas`. El Rad ID de Clínica
Parque está en `integration_id_1`. El sello es opcional.

## API y formulario

`GET /api/config/users/<user_id>/medical-data` incluye `sello_digital` (nombre o
`null`). El POST multipart permite `firma_digital` y `sello_digital` por separado.
Omitir un archivo conserva el anterior; enviar uno nuevo reemplaza solamente su
vínculo. Se admiten imágenes PNG, JPEG y GIF decodificables, de hasta 5 MB y
16 millones de píxeles. Los archivos reemplazados se conservan en disco.

Omitir `firma_habilitada` conserva el estado existente, salvo al cargar la primera
firma, que se habilita automáticamente. Un valor explícito `true` o `false` tiene
prioridad. Cargar únicamente un sello no habilita una firma inexistente.

El documento autorizado del paciente devuelve `document.signatures[].stamp_image`
como PNG embebido o `null`. La firma y el sello usan el mismo control de identidad
inequívoca y habilitación. Se presentan de forma independiente, con el sello
debajo de la firma, tanto en pantalla como al imprimir.

## Importación

Aplicar primero `deployment/migrations/20261026_medical_stamp.sql` y recargar el
backend. Desde la raíz del backend:

```bash
venv/bin/python deployment/import_medical_images.py
venv/bin/python deployment/import_medical_images.py --apply --report media/firmas/import-20261026.json
```

El primer comando solo consulta y muestra la vista previa. El segundo copia los
pares `<Rad ID>.gif` / `s<Rad ID>.gif` y actualiza sus vínculos en una transacción.
Los originales permanecen intactos. La opción `--source` cambia la carpeta de
origen; `--destination` debe mantenerse en `media/firmas` para uso por la API.

La auditoría privada conserva el usuario, los valores anteriores, los nuevos
nombres y los archivos creados. Usar un archivo de auditoría nuevo para cada
aplicación: repetir el mismo `--report` sobrescribe esa auditoría.

Se omiten IDs sin coincidencia, duplicados, usuarios de otro rol, pares incompletos,
imágenes inválidas y conflictos con vínculos o archivos existentes. Un par ya
vinculado no se modifica ni vuelve a habilitar si fue deshabilitado después.
Si falla la transacción, se eliminan solamente los archivos creados en ese intento.

Para revertir una importación, usar los campos `before` del informe y restaurar
`firma_digital`, `sello_digital`, `firma_habilitada` y `fecha_actualizacion` en una
transacción, por `user_id`. Antes, comprobar que los vínculos actuales aún
coincidan con `after`, para preservar ediciones posteriores. Los archivos
enumerados en `created_files` solo pueden borrarse después de verificar que ningún
registro los referencia. No es necesario eliminar la columna del sello.

## Verificación

```bash
MEDICAL_IMAGE_DB_TESTS=1 venv/bin/python tests/test_medical_images.py
venv/bin/python tests/test_infoparque_contract.py
venv/bin/python tests/test_patient_report_document.py
```

Las pruebas de PostgreSQL crean exclusivamente tablas temporales por conexión.
En el frontend, `node tests/medical-images-ui.cjs` y
`node tests/patient-report-ui.cjs` usan cuentas sintéticas y APIs interceptadas.
En este servidor, Chromium requiere anteponer
`FONTCONFIG_FILE=/tmp/nextris-report-browser-libs/fonts.conf` y
`LD_LIBRARY_PATH=/tmp/nextris-report-browser-libs/root/usr/lib/x86_64-linux-gnu`.
