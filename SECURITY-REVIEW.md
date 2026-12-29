# Revisión de seguridad e integridad: exportación de decisiones duplicadas

Fecha: 2026-12-02

## Alcance

Revisión de solo lectura del endpoint
`GET /photos/api/inventory/duplicate-review/export`, su servicio exportador,
el modelo de revisiones, el flujo de guardado de decisiones, el reset del
inventario y las pruebas específicas existentes. No se ejecutaron pruebas,
migraciones, trabajos ni operaciones de base de datos.

## Resumen de hallazgos

| # | Severity | File | Lines | Vulnerability | Confidence |
|---|----------|------|-------|---------------|------------|
| 1 | 🟠 HIGH | `app/services/multimedia_duplicate_review_export.py` | 90-116 | La exportación no es un respaldo recuperable del inventario que elimina el reset; no existe un flujo de restauración/remapeo | 10/10 |
| 2 | 🟡 MEDIUM | `app/routes/photos.py` | 354-362 | El endpoint no aplica autenticación/autorización y expone rutas, nombres, hashes y decisiones; tampoco fija `Cache-Control: no-store` | 9/10 |
| 3 | 🟡 MEDIUM | `app/services/multimedia_duplicate_review_export.py` | 76-82 | Una decisión desconocida no vacía puede considerarse íntegra aunque el flujo de guardado solo admite `keep` y `candidate` | 9/10 |

## Detalle

### 1. No es suficiente para recuperar el inventario — HIGH

El exportador incluye cada decisión, su clave `file_id`, el digest revisado,
el estado y la fecha, además de ciertos campos del `MultimediaFile`
relacionado. El reset, en cambio, elimina decisiones y otras tablas
operativas, entre ellas archivos, raíces, carpetas y manifiestos. El JSON no
incluye esos datos completos y no hay un importador que restaure las
decisiones.

Los IDs de `MultimediaFile` no son una clave segura para reasociar decisiones
después de volver a indexar: podrían cambiar. La ruta y el SHA exportados
pueden ayudar a buscar una coincidencia, pero no garantizan una identidad
estable ni una restauración inequívoca. Por tanto, este archivo sirve como
exportación de decisiones para consulta, pero no reemplaza un respaldo
recuperable de los datos que borra el reset.

### 2. Falta control de acceso y política explícita de caché — MEDIUM

La ruta no aplica autenticación ni autorización dentro de la aplicación.
Quien pueda alcanzar el endpoint puede obtener rutas locales, nombres,
hashes y decisiones humanas. No se encontró una política específica de caché
para esta respuesta; debería emitirse `Cache-Control: no-store` si esos datos
no deben persistir en clientes o proxies. La restricción de red externa, si
existe en una instalación, no sustituye un control de acceso verificable en
la aplicación.

### 3. Validación semántica incompleta de decisiones — MEDIUM

El flujo de guardado admite los estados `keep` y `candidate` (y usa
`undecided` como instrucción para retirar la fila). El exportador conserva
cualquier cadena no vacía y no informa como error una decisión desconocida.
Así, un valor no soportado puede aparecer con `integrity.valid: true` aunque
no exista una interpretación o restauración definida para él.

## Integridad y consistencia observadas

- El SHA-256 se calcula sobre JSON canónico UTF-8, con claves ordenadas y
  separadores compactos; el campo del checksum se pone a `null` durante el
  cálculo. Esto permite detectar alteraciones accidentales si el consumidor
  recalcula el digest. No autentica el origen: quien modifique el documento
  también puede recalcular el checksum.
- El servicio obtiene el recuento y las filas en la misma conexión y
  transacción SQLite, y compara el total exportado con el de la tabla.
- El `LEFT JOIN` conserva decisiones huérfanas en la salida y registra un
  error de integridad. También informa si el digest revisado difiere del SHA
  actual. La ruta devuelve HTTP 200 incluso si `integrity.valid` es falso;
  el consumidor debe rechazar esos documentos para cualquier uso de
  recuperación.
- La exportación conserva literalmente decisiones no habituales; el problema
  es que no las clasifica como inválidas.

## Pruebas existentes y brechas

`tests/test_multimedia_duplicate_review_export.py` contiene dos pruebas:

1. Verifica una exportación con `keep`, `candidate` y `custom_state`, los
   recuentos, la ruta asociada, la recomputación del checksum y que los
   registros no cambian.
2. Verifica que una decisión huérfana se conserva y que el documento se marca
   inválido.

Casos adicionales imprescindibles antes de considerar terminada esta fase:

1. Definir y probar una restauración que vuelva a asociar las decisiones tras
   un reset/reindexado mediante una clave estable, incluyendo detección de
   coincidencias ambiguas. Hoy no existe esa capacidad; hasta entonces, no
   usar este JSON como respaldo único antes del reset.
2. Verificar que decisiones no soportadas, fechas inválidas y hashes
   inconsistentes hacen que `integrity.valid` sea falso, y que un consumidor
   no acepte una exportación inválida para restaurar.
3. Probar el comportamiento de autorización y la cabecera `Cache-Control` en
   el endpoint cuando se añadan esos controles.

## Conclusión

El JSON es una exportación verificable de las decisiones observadas, no un
respaldo completo ni restaurable del inventario multimedia. Antes de limpiar
datos, se necesita proteger el endpoint, definir la semántica de estados
desconocidos y, si el objetivo es recuperar las decisiones, implementar y
probar un mecanismo de restauración con correspondencia estable. Un checksum
válido por sí solo no demuestra que la exportación sea completa ni auténtica.
