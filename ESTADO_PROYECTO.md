# Estado actual del proyecto - organizando-fotos

> **Actualizado:** 3 de diciembre de 2026
> **Rama actual:** `feature/multimedia-folder-inventory`
>
> **Versión:** 2.0.0-dev

## Resumen ejecutivo

`organizando-fotos` es una aplicación web Flask para escanear, clasificar y gestionar archivos multimedia mediante SQLite. El proyecto cuenta con una arquitectura modular basada en blueprints, formularios Jinja y JavaScript vanilla.

El trabajo más reciente se ha concentrado en integrar el escaneo de fotos con el catálogo persistente y corregir el guardado de resúmenes:

- La interfaz de escaneo está unificada en `/fotos`; la ruta antigua `/photos/scanner` redirige allí por compatibilidad.
- El análisis muestra progreso en tiempo real y guarda resultados mediante `/scan/save`.
- Los resultados pueden guardar un resumen general y el detalle de las carpetas analizadas.
- Se incorporaron los contadores de imágenes, videos y audio al flujo de fotos.
- El modelo `PhotoScanSummary.directory` se definió como obligatorio y se alineó con el guardado existente.
- El menú principal enlaza directamente al centro de fotos y al análisis de contenido.

## Estado de etapas

- **Etapa 3A:** completada. Se superaron 30 pruebas focalizadas.
- **Etapa 3B:** implementadas la detección de cobertura desde SQLite, la reutilización del manifiesto activo, la actualización y la verificación completa con reanudación.
- **Actualización desde una subcarpeta:** se redescubre la raíz registrada para conservar su cobertura. La generación activa se mantiene hasta promover una candidata completa. Se reconcilian ausencias en carpetas confirmadas y se conservan los SHA cuyos indicadores de cambio coinciden.
- **Verificación:** se guarda el alcance durante el descubrimiento y se aprovechan los hashes confirmados por el mismo trabajo SHA-256 al reanudarlo.
- **Validación 3B:** 12 pruebas focalizadas superadas con SQLite y archivos temporales.
- **Etapa 3C:** inicio SHA-256 manual por defecto o automático tras validar y promover el descubrimiento. El backend guarda la opción y el alcance, recupera solicitudes pendientes tras un reinicio y vincula como máximo un trabajo automático a cada descubrimiento. Un fallo de lanzamiento conserva el manifiesto activo y deja disponible la recuperación manual.
- **Validación 3C:** 8 pruebas focalizadas superadas con SQLite y archivos temporales, incluida la ejecución de un worker de descubrimiento real en el entorno de pruebas.
- **Etapa 3D.1:** análisis de arquitectura completado. Se propone extraer metadatos en una fase independiente y reutilizar los embebidos por SHA-256, con los XMP asociados por archivo.
- **Etapa 3D.2:** diagnóstico aislado en `scripts/diagnostico_exiftool.py`. ExifTool 13.64 procesó 25 muestras autorizadas en Windows (8 JPEG, 7 CR2 y 10 MP4), con cero errores de extracción y una advertencia menor en MP4. El diagnóstico individual tardó 10,532 s y generó 42.513 bytes de JSON.
- **Comparativa 3D.2:** tres rondas alternadas sobre los mismos 25 archivos y etiquetas. Mediana para la muestra completa de 10,468 s con un proceso por archivo y 1,361 s en un solo lote (7,69×), con resultados equivalentes. Se recomienda probar lotes acotados antes de introducir un proceso persistente y reservar FFprobe para carencias técnicas observadas en otros formatos. Quedan por validar HEIC, XMP asociados y nombres Unicode con ExifTool real.
- **Etapa 3D.3:** motor independiente de metadatos ExifTool y tablas aditivas `multimedia_metadata` y `multimedia_metadata_job`. La extracción usa rutas del manifiesto activo y guarda resultados por ruta normalizada sin crear filas en `multimedia_file`. Los campos básicos existentes siguen perteneciendo al indexador SHA-256. El nuevo JSON agrupa etiquetas por origen y conserva fechas alternativas. Solo se calcula UTC cuando consta un desplazamiento.
- **Validación 3D.3:** 10 pruebas focalizadas superadas con SQLite temporal, fixtures y subprocesos simulados. Lotes configurables de 25 archivos por defecto, con 30 s por intento y hasta 90 s para dividir un lote fallido con la configuración predeterminada. Quedan aplazados los sidecars, workers, recuperación automática e interfaz.
- **Etapa 3D.4:** worker independiente de metadatos con inicio manual por API, heartbeat, parada cooperativa y reanudación. Los resultados y checkpoints se confirman juntos por lote. Al reanudar se conservan los resultados correctos, incluso en modo forzado, y se reintentan los errores. El trabajo mantiene un bloqueo sobre la raíz registrada y sobre su generación activa.
- **Validación 3D.4:** 12 pruebas focalizadas superadas con SQLite y archivos temporales y subprocesos simulados. En Windows se usa un objeto de trabajo para contener ExifTool. Si la identidad del worker no se puede verificar, se conserva su bloqueo.
- **Etapa 3D.5:** el inventario comparte el selector con la extracción de metadatos y recupera el trabajo de ese ámbito al recargar la pestaña. La cobertura cuenta archivos vigentes y archivos procesados sin metadatos relevantes. La vista individual consulta SQLite sin leer los originales. El seguimiento conserva el último estado al perder HTTP y reintenta sin consultar en paralelo.
- **Validación 3D.5:** cuatro pruebas focalizadas con SQLite temporal y comprobaciones JavaScript con transporte y DOM simulados. El inicio automático y los XMP asociados siguen aplazados.
- **Validación funcional previa a 3D.6:** con ExifTool 13.64 y SQLite aislada en Windows, el descubrimiento registró 25 archivos autorizados. Se extrajeron los 25 sin SHA previo, se reutilizaron los 25 en la segunda ejecución y se extrajeron de nuevo los 25 en modo forzado. El índice SHA posterior coincidió con las huellas iniciales. La extracción registró una advertencia de ExifTool y ningún error.
- **Recuperación y aislamiento:** la parada coordinada y la terminación controlada de un worker con ExifTool activo conservaron un checkpoint y reanudaron los 24 archivos pendientes. No quedaron procesos ExifTool huérfanos observados. Pasaron los bloqueos, las migraciones desde 3C y en blanco y la auditoría de las conexiones SQLite de los workers. Se conservaron las huellas de las muestras y de la base habitual. El servidor temporal devolvió HTTP 200 con el panel incluido.
- **Segunda revisión manual:** 13 de 14 comprobaciones superadas. Confirmada la visualización de GPS en archivos MP4. El fallo restante del explorador se reprodujo al seleccionar la raíz de una unidad: el aislamiento impide enumerarla (HTTP 503), mientras que la ruta autorizada y el selector de carpetas inventariadas responden HTTP 200.
- **Validación manual 3D.5 completada:** 14 de 14 comprobaciones superadas. La reprueba en navegador del selector aislado pasó sus seis puntos, incluidos Unicode y símbolos, regreso a la carpeta superior, error visible, continuación de la navegación y selección de `C:\Pruebas\multimedia`. La revisión manual también confirmó la visualización de GPS en MP4. El código de la aplicación habitual se conservó.
- **Análisis 3D.6.1:** SHA-256 reabre las imágenes mediante Pillow o rawpy para poblar seis columnas básicas. El único consumidor funcional de esos campos es el detalle de duplicados exactos, que muestra dimensiones y fecha de captura. Los grupos exactos, la exportación y restauración de decisiones, el análisis visual y las miniaturas funcionan con otras dependencias.
- **Etapa 3D.6.2:** SHA-256 lee por bloques y comprueba la identidad del archivo entre el `stat` previo, el descriptor abierto y la ruta al terminar. Mantiene la reutilización, la verificación forzada, los checkpoints y la invalidación de resultados incompatibles. El modelo `multimedia_file` prescinde de `width`, `height`, `format`, `captured_at`, `camera_make` y `camera_model`. La revisión de duplicados toma dimensiones y fecha únicamente de `multimedia_metadata` cuando el registro embebido sigue vigente. La referencia previa para 3D.6.3 es `benchmark-3D.6.1-fuentes.zip`, con el HEAD base y un SHA-256 por archivo en `REFERENCIA.json`.
- **Criterio hasta producción:** se puede prescindir de la compatibilidad con inventarios históricos regenerables si añade complejidad, duplicación o mantenimiento. El propietario realizará el vaciado manual cuando proceda. El criterio excluye los originales, las decisiones manuales y los datos ajenos al inventario.
- **Validación 3D.6.2:** 62 pruebas focalizadas superadas entre las ejecuciones, con SQLite y archivos temporales. Se verificaron la lectura SHA sin parsers, el manifiesto y la recuperación, el detalle de duplicados en ambos órdenes de extracción, las tres consultas por página, y la adaptación idempotente con reversión ante dependencias e integridad referencial.
- **Etapa 3D.6.3:** validación funcional y comparativa completadas. Se confirma la eliminación de las 15 llamadas a parsers durante SHA nuevo y la equivalencia del inventario y los grupos exactos. El ahorro de mediana del SHA nuevo fue del 3,49 % en esta muestra. El flujo completo fue más lento en dos rondas por la fase de metadatos. La diferencia no se reprodujo en el control instrumentado. Se conserva la simplificación y no se cambia código.

### Comparación de rendimiento 3D.6.3

Se verificaron el ZIP anterior y las huellas SHA-256 de sus 121 entradas. Cada pasada usó una copia temporal del código, un proceso Python 3.12.3, una SQLite 3.45.1 independiente y el mismo manifiesto de 25 originales. La muestra sumó 2.753.395.128 bytes en 8 JPEG, 7 CR2 y 10 MP4. Los MP4 concentraron el 92,5 % de los bytes. La auditoría de las conexiones SQLite rechazó rutas ajenas al directorio temporal.

Se ejecutaron tres pares por escenario en serie y con orden alterno, con un único ejecutor síncrono por versión. En A y C empezó la versión anterior en las rondas 1 y 3. En B y D empezó la actual en esas rondas. Se excluyeron el arranque de Flask, el descubrimiento y la indexación de preparación de B y C. D suma el tiempo de SHA y el de un lote de extracción independiente con ExifTool 13.64. Los recuentos de invocaciones se recogieron en pasadas separadas. La caché del sistema quedó en su estado normal. La regla de auditoría del arnés interpretó mal el evento de lanzamiento de ExifTool en Windows y bloqueó el primer intento de D. Ese intento se descartó y se repitió con otra base temporal y la regla corregida.

| Escenario | Mediana anterior (s) | Mediana actual (s) | Ahorro (s) | Reducción | Aceleración |
|---|---:|---:|---:|---:|---:|
| A · SHA nuevo | 8,777 | 8,471 | 0,306 | 3,49 % | 1,036× |
| B · SHA reutilizado | 0,505 | 0,514 | −0,009 | −1,78 % | 0,982× |
| C · SHA forzado | 8,452 | 8,574 | −0,122 | −1,45 % | 0,986× |
| D · SHA nuevo + metadatos | 10,341 | 10,953 | −0,612 | −5,91 % | 0,944× |

| Escenario y versión | Ronda 1 (s) | Ronda 2 (s) | Ronda 3 (s) | Mínimo a máximo (s) | Mediana archivos/s | Mediana MiB/s de SHA |
|---|---:|---:|---:|---:|---:|---:|
| A anterior | 8,777 | 8,734 | 9,218 | 8,734–9,218 | 2,848 | 299,157 |
| A actual | 8,458 | 8,471 | 9,661 | 8,458–9,661 | 2,951 | 309,979 |
| B anterior | 0,505 | 0,556 | 0,499 | 0,499–0,556 | 49,473 | — |
| B actual | 0,545 | 0,514 | 0,500 | 0,500–0,545 | 48,605 | — |
| C anterior | 10,252 | 8,452 | 8,433 | 8,433–10,252 | 2,958 | 310,680 |
| C actual | 8,390 | 8,574 | 8,625 | 8,390–8,625 | 2,916 | 306,254 |
| D anterior | 10,313 | 10,393 | 10,341 | 10,313–10,393 | 2,418 | 305,593 |
| D actual | 11,738 | 10,953 | 10,322 | 10,322–11,738 | 2,283 | 306,347 |

Cada pasada procesó un manifiesto de 25 archivos con cero errores. A, C y D calcularon los 25 hashes y leyeron los 2.753.395.128 bytes lógicos de los archivos. B reutilizó los 25 hashes con cero bytes de contenido leídos para SHA. En D, archivos/s usa el tiempo combinado y MiB/s usa solo la fase SHA. Estas tasas describen la carga lógica y no estiman lecturas físicas.

Por separado, la mediana de descubrimiento fue de 0,134 s en la versión anterior (0,127–0,154 s) y de 0,135 s en la actual (0,127–0,152 s), sobre 12 descubrimientos por versión.

En SHA aislado, A ahorró 0,306 s de mediana, con rangos de ambas versiones solapados. B añadió 9 ms y C 122 ms de mediana. En D, la mediana de la fase SHA pasó de 8,593 a 8,571 s. La diferencia del flujo completo se concentró en la extracción, que tomó 1,746 / 1,751 / 1,748 s antes y 3,167 / 2,403 / 1,737 s ahora. En la tercera ronda, el flujo completo actual fue 0,020 s más rápido. Los módulos de extracción y las funciones de validación y lectura del manifiesto coincidieron entre versiones. En el control posterior, la extracción completa duró 1,714 s antes y 1,718 s ahora, con 1,307 y 1,315 s en el lote ExifTool. El origen de los dos aumentos puntuales sigue sin determinarse. Los resultados se limitan a esta muestra y a las condiciones de caché observadas.

| Pasada de control | Pillow anterior → actual | rawpy anterior → actual | ExifTool anterior → actual |
|---|---:|---:|---:|
| A · SHA nuevo | 8 → 0 | 7 → 0 | 0 → 0 |
| B · SHA reutilizado | 0 → 0 | 0 → 0 | 0 → 0 |
| C · SHA forzado | 8 → 0 | 7 → 0 | 0 → 0 |
| D · SHA nuevo + metadatos | 8 → 0 | 7 → 0 | 2 → 2 |

Las dos invocaciones de ExifTool corresponden a la consulta de versión y al lote de metadatos. El SHA funcionó con una ruta de ExifTool inexistente. Los registros normalizados y sus payloads coincidieron en 10 extracciones antes y después del SHA, con 25 resultados procesados, una advertencia y cero errores por extracción. La extracción previa dejó los registros sin digest después de indexar.

Coincidieron los 25 hashes con la lectura independiente de los originales. Ambas versiones dieron cero grupos exactos en esta muestra. Dos JPEG sintéticos idénticos formaron un grupo en cada versión y mantuvieron `keep` y `candidate`, incluidas sus fechas, al reutilizar y forzar el SHA. En la candidata, la consulta del grupo devolvió los metadatos vigentes y excluyó un SHA incompatible y una contradicción en el manifiesto. La comprobación de los originales antes y después confirmó hashes, tamaño, mtime e identidad de archivo coincidentes.

El esquema limpio y el antiguo adaptado se comprobaron en SQLite temporales. Tras eliminar las seis columnas, el esquema adaptado coincidió con el nuevo, conservó sus índices y la relación de revisión con borrado en cascada, pasó las comprobaciones de integridad y arrancó correctamente dos veces. El esquema limpio también arrancó por segunda vez. El script rechazó una copia con inventario y decisiones y la dejó idéntica byte a byte.

### Vaciado manual y adaptación del esquema (3D.6.2)

1. Con la aplicación abierta y sin trabajos activos, descargar `multimedia-duplicate-reviews.json` desde `http://127.0.0.1:5000/photos/api/inventory/duplicate-review/export` (ajustar host y puerto si procede). Verificar que `integrity.valid` sea `true` y que coincidan `database_decision_count` y `exported_decision_count`. Si falla la verificación, detener el procedimiento. Si hay decisiones que conservar, guardar también una copia de seguridad consistente de SQLite antes del vaciado.
2. Abrir **Inventario multimedia** y confirmar **Vaciar datos del inventario**. La operación elimina las decisiones `keep` y `candidate` junto con las filas de `multimedia_metadata_checkpoint`, `multimedia_metadata`, `multimedia_metadata_job`, `multimedia_duplicate_review`, `multimedia_visual_job`, `multimedia_index_job`, `multimedia_discovery_job`, `multimedia_operation_lock`, `multimedia_discovered_file`, `multimedia_folder`, `multimedia_root` y `multimedia_file`. Tras confirmar el éxito, detener la aplicación y sus workers.
3. Desde el directorio del proyecto ejecutar `.\.venv\Scripts\python.exe -m migrations.drop_multimedia_file_metadata_columns .\data\multimedia.db`, usando la ruta efectiva si la base es otra. Requiere SQLite 3.35 o posterior. El vaciado deja las tablas necesarias en el estado esperado. El script comprueba que las dos tablas afectadas por la relación de revisión estén vacías, elimina las columnas en una transacción y comprueba sus claves foráneas. Una dependencia de esquema inesperada cancela la transacción completa. [Documentación de SQLite](https://www.sqlite.org/lang_altertable.html#altertabdropcol)
4. Reiniciar con `.\.venv\Scripts\python.exe run.py` o con el lanzador habitual.
5. Registrar de nuevo las raíces, ejecutar el descubrimiento y regenerar el SHA-256. Ejecutar la extracción de metadatos si se necesitan dimensiones o fecha de captura y el análisis visual si se necesitan similitudes.

El JSON exportado permite previsualizar la restauración mediante `resolve_duplicate_review_restore(payload)` y aplicar después las coincidencias elegibles con `restore_duplicate_reviews(payload, preview)`, en un contexto Flask de la base ya regenerada. El motor requiere coincidencia exacta de ruta normalizada y SHA-256, valida los grupos y detecta conflictos. Los archivos movidos, modificados, ausentes o ambiguos y las decisiones con conflictos quedan pendientes de revisión. La aplicación dispone de la descarga por HTTP, mientras que la restauración se invoca desde el servicio Python.

### Archivos del futuro checkpoint de GitHub

- Documentación y configuración: `AGENTS.md`, `ESTADO_PROYECTO.md`, `config.py` y `.gitignore`.
- Aplicación: `app/__init__.py`, `app/models/__init__.py`, `app/models/database.py`, `app/models/multimedia.py`, `app/routes/photos.py` y `app/routes/tables.py`. De `app/routes/maintenance.py` se incluyen únicamente las protecciones de las tablas de metadatos.
- Servicios en `app/services/`: `duplicate_review.py`, `multimedia_folder_discovery.py`, `multimedia_indexer.py`, `multimedia_inventory_reset.py`, `multimedia_metadata.py`, `multimedia_metadata_jobs.py`, `multimedia_metadata_view.py`, `multimedia_metadata_worker.py`, `multimedia_operation_lock.py` y `multimedia_worker_process.py`.
- Interfaz: `app/static/js/multimedia_inventory.js`, `app/static/js/multimedia_metadata.js`, `app/templates/photos/inventory.html`, `app/templates/photos/metadata_detail.html` y `app/templates/photos/metadata_panel.html`. El tema global de `app/static/css/style.css` y las plantillas de gestión genérica de registros quedan fuera.
- Esquema y diagnóstico: `migrations/add_multimedia_metadata.py`, `migrations/add_multimedia_metadata_workers.py`, `migrations/drop_multimedia_file_metadata_columns.py` y `scripts/diagnostico_exiftool.py`.
- Pruebas en `tests/`: `test_duplicate_review.py`, `test_multimedia_folder_discovery.py`, `test_multimedia_indexer.py`, `test_multimedia_file_metadata_schema.py` y `test_multimedia_metadata.py`. `test_maintenance_tables.py` acompaña la gestión genérica de registros y su vía de vaciado, que quedan fuera.

Excluir `benchmark-3D.6.1-fuentes.zip`, los artefactos temporales del benchmark, bases SQLite y sus archivos auxiliares, `data/import_reports/`, `logs/`, `app/services/logs/` y archivos generados como `__pycache__/`.

## Estado funcional

### Completado

#### Centro de fotos
- [x] Hub de navegación en `/photos/`.
- [x] Escaneo de carpetas con selección de tipo, progreso mediante SSE y procesamiento en segundo plano.
- [x] Resumen por tipo de archivo y por extensión.
- [x] Guardado del resumen general y detalle de carpetas.
- [x] Listado y edición de resúmenes guardados.
- [x] Explorador de directorios compatible con rutas de Windows.
- [x] Analizador individual de archivos e extracción básica de metadatos.

#### Catálogo de videos
- [x] CRUD de películas y videos.
- [x] Búsqueda por título y descripción.
- [x] Filtros por categoría, año y tipo de medio.
- [x] Gestión de tipos de soporte físicos o digitales.
- [x] Importación de datos desde CSV y SQL.
- [x] Paginación e índices de base de datos.

#### Tablas dinámicas
- [x] Creación y eliminación de tablas personalizadas.
- [x] Gestión de campos y tipos: texto, entero, decimal, fecha, datetime y booleano.
- [x] CRUD de registros.
- [x] Salvaguardas para tablas con datos o referencias externas.
- [x] Sincronización de metadatos para tablas SQLite existentes.

#### Mantenimiento
- [x] Panel con estadísticas en tiempo real.
- [x] Gestión de tipos de archivo y tipos de soporte.
- [x] Copias de seguridad SQLite bajo demanda.
- [x] Exportación e importación en CSV, TXT y SQL.
- [x] Validación de estructura y backup antes de modificaciones.
- [x] Identificación de tablas operativas y tablas del sistema.
- [x] Logs UTF-8 con rotación.

#### Rendimiento y despliegue
- [x] Cache con Flask-Caching y tiempo de vida de cinco minutos.
- [x] Utilidades compartidas de fecha y de metadatos.
- [x] Índices sobre año, categoría y tipo de medio en `movies`.
- [x] Configuración Docker y Docker Compose.
- [x] Configuración de Nginx y supervisor para VPS.
- [x] Documentación que excluye el hosting compartido incompatible.

### En desarrollo

#### Fotos
- [ ] Consolidar por completo el analizador individual y el scanner por lotes.
- [ ] Incorporar una ubicación de GPS de forma más visible cuando el EXIF esté disponible.
- [ ] Previsualizaciones y lazy loading para directorios con muchas imágenes.
- [ ] Verificar la persistencia detallada con datos reales y escenarios de error.

#### Tablas dinámicas
- [ ] Relaciones entre tablas mediante claves foráneas desde el asistente de creación.
- [ ] Revisión integral del mantenimiento y la eliminación de tablas.

#### APIs y robustez
- [ ] Estandarizar respuestas y manejo de errores.
- [ ] Paginación y rate limiting en APIs públicas.
- [ ] Documentación Swagger/OpenAPI.
- [ ] Pruebas automáticas de integración y de rutas.

### Planificado

- Dashboard con gráficos y tendencias de escaneo.
- Detección de duplicados por hash MD5/SHA256.
- Búsqueda avanzada por metadatos EXIF.
- Galería visual con miniaturas.
- Operaciones masivas sobre resultados.
- Exportación adicional a JSON y XML.
- Sistema de usuarios y autenticación.
- Organización automática de archivos.
- Redimensionado, thumbnails y marcas de agua.
- Integración con servicios en la nube.
- Alternativa a SQLite para despliegues concurrentes grandes.

## Arquitectura actual

### Backend

```text
app/
├── routes/          # Blueprints Flask por funcionalidad
├── models/          # SQLAlchemy y sincronización de esquema
├── services/        # Scanner, metadatos, caché y utilidades
├── templates/       # Vistas Jinja organizadas por sección
└── static/          # CSS y JavaScript
```

Los principales blueprints son:

- `main`: página principal, análisis de contenido y explorador.
- `photos`: centro de fotos, inventario y resúmenes.
- `videos`: catálogo y CRUD de películas.
- `maintenance`: estadísticas, backups, exportaciones y configuraciones.
- `tables`: tablas dinámicas y registros.
- `api`: operaciones JSON para carpetas y tipos de archivo.

### Base de datos

SQLite se encuentra en `data/multimedia.db`. Las tablas principales incluyen:

- `photos_scan`: detalle resumido por carpeta escaneada.
- `photos_scan_summary`: resumen agregado de cada escaneo.
- `movies`: catálogo legacy de videos.
- `file_types`: extensiones permitidas por categoría.
- `tipo_soporte`: catálogo de soportes físicos y digitales.
- `dynamic_table` y `table_field`: metadatos de tablas dinámicas.

El arranque de la aplicación crea las carpetas necesarias, registra los blueprints y ejecuta `db.create_all()`. Las migraciones específicas permanecen en `migrations/` y `database/`.

### Frontend

- Bootstrap 5.
- Jinja2.
- JavaScript vanilla.
- Server-Sent Events para progreso en tiempo real.
- Explorador de carpetas integrado.

## Base verificable

Comprobaciones realizadas el 28 de noviembre de 2026:

- [x] Python compila los paquetes de `app`, scripts de `database/`, migraciones y pruebas principales.
- [x] `test_optimizations.py`: 6 comprobaciones pasadas y 0 fallidas.
- [x] Los índices `idx_movie_year`, `idx_movie_category` e `idx_movie_mediatype` están definidos y existen.
- [x] Flask-Caching y sus servicios de caché están presentes.
- [x] `requirements.txt` incluye las dependencias declaradas.
- [x] El arranque completo fue verificado con el entorno `.venv`; la ruta raíz respondió HTTP 200.
- [ ] Falta una suite pytest o unittest integrada y reproducible.
- [ ] Los scripts `test_live.py`, `test_scanner.py` y `test_optimizations.py` son actualmente herramientas de comprobación manual o diagnóstica, no una suite automatizada completa.

## Cambios locales pendientes

El repositorio contiene modificaciones sin confirmar, principalmente relacionadas con el scanner y el modelo de resúmenes de fotos:

- `app/models/database.py`
- `app/routes/main.py`
- `app/templates/base.html`
- `app/templates/photos/hub.html`
- `data/multimedia.db`
- `data/multimedia.bk`

Antes de publicar estos cambios conviene ejecutar la aplicación y validar:

1. Escanear una carpeta con subdirectorios.
2. Guardar el resultado desde la pantalla de análisis de contenido.
3. Confirmar en SQLite las filas de `photos_scan` y `photos_scan_summary`.
4. Abrir el listado de resúmenes y comprobar los contadores y tamaños.
5. Validar el analizador individual de imágenes y videos.

## Próximos objetivos

### Alta prioridad

1. Completar las pruebas manuales del nuevo flujo de guardado.
2. Crear tests automatizados con Flask y SQLite temporal.
3. Documentar y estabilizar los endpoints de escaneo.
4. Terminar las relaciones FK en tablas dinámicas.
5. Mejorar validación y mensajes de error de las APIs.

### Media prioridad

1. Dashboard de estadísticas.
2. Detección básica de duplicados.
3. Galería visual con thumbnails.
4. Exportación a JSON.
5. Búsqueda avanzada por metadatos.

### Baja prioridad

1. Sistema de usuarios y autenticación.
2. Integración con servicios cloud.
3. Procesamiento avanzado de imágenes.
4. Interfaz móvil o PWA.
5. Migración a PostgreSQL para escenarios con concurrencia elevada.

## Riesgos técnicos

- SQLite puede limitar la concurrencia en despliegues con varios usuarios.
- Las migraciones son parcialmente manuales y necesitan más automatización.
- No existe autenticación ni autorización.
- La cobertura automatizada de tests es insuficiente.
- Algunas implementaciones antiguas conviven con el nuevo flujo de fotos.
- Los procedimientos de backup deben validarse de forma periódica.

## Recursos

- Repositorio: https://github.com/cruedac/organizando-fotos
- Rama: `feature/multimedia-folder-inventory`
- Inicio local: `python run.py`
- Documentación adicional: `README.md`, `GUIA_USUARIO.md`, `CAMBIOS_SCANNER.md`, `RESUMEN_OPTIMIZACIONES.md` y `deploy/README.md`
