# Estado actual del proyecto - organizando-fotos

> **Actualizado:** 18 de diciembre de 2026
> **Rama actual:** `feature/multimedia-folder-inventory`

### Papelera de fotos duplicadas · 18 de diciembre de 2026

- Centro de Fotos permite revisar 24 candidatas por página y confirmar la selección localmente en Windows. Requiere pywin32 y discos fijos con papelera.
- Se comprueban los dos SHA-256 y se protege la copia elegida para conservar. Cada envío confirmado marca el inventario como ausente y los metadatos integrados como desactualizados. Se mantienen las decisiones, los manifiestos y las tablas legacy.
- Si se interrumpe el proceso entre el reciclaje y la confirmación de SQLite, comprobar la papelera y actualizar el inventario. Sin reanudación automática.
- Validación con SQLite temporal, fallos simulados y reciclaje real de un archivo temporal.

### Ubicación en el explorador y el detalle EXIF

Se guarda `location_name` en el JSON de metadatos sin migración. Se prioriza la localidad de la foto. Con solo GPS se indica la localidad más cercana hasta 25 km. Para registros anteriores se muestra al consultar y se guarda al reutilizar los metadatos.

Catálogo local adaptado de [GeoNames cities500](https://download.geonames.org/export/dump/) (17/12/2026, [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/)). `scripts/build_places.py` filtra barrios y agrupa localidades por zonas en `app/places.zip`. Las coordenadas se consultan sin conexión.

El selector de carpetas del inventario muestra un árbol con una fila por carpeta. La flecha despliega la rama y el nombre selecciona el ámbito. Al abrirlo se muestra la carpeta actual resaltada.

Explorador multimedia. «Calcular / recalcular» permite iniciar SHA-256, EXIF o análisis visual para la carpeta seleccionada. El modo predeterminado reutiliza resultados vigentes. Se confirma el recálculo completo y la inclusión de subcarpetas cuando la vista solo muestra archivos directos. «Ver trabajos» abre el ámbito correspondiente del inventario.

El visor del Explorador permite recorrer las imágenes del ámbito seleccionado con «Anterior», «Siguiente» y las flechas del teclado, incluso al cambiar de página de miniaturas.

Explorador multimedia. «Ver miniaturas» alterna entre lista y galería paginada de imágenes del ámbito seleccionado. Las miniaturas se cargan bajo demanda y las fotos sin SHA-256 se previsualizan en memoria. Al pulsar una foto se muestra el original ajustado a pantalla o a tamaño real. Los formatos sin soporte nativo se renderizan en memoria cuando el decodificador y el límite de píxeles lo permiten.

Duplicados exactos. Las copias con el mismo SHA-256 comparten una miniatura JPEG de hasta 320 × 240 píxeles. La reducción precede a la rotación EXIF. «Abrir carpeta» abre el directorio de cada copia en el Explorador de Windows desde una sesión local, previa validación del registro y de la ruta.

Análisis visual incremental. Los trabajos del inventario cuentan desde el inicio los resultados vigentes según el manifiesto activo y solo abren imágenes pendientes, desactualizadas o con errores previos. Al reanudar se respeta el último archivo confirmado y se evita duplicar el recuento de reutilizados. La velocidad excluye las imágenes reutilizadas. El análisis forzado sigue disponible.

«Buscar duplicados» en los resúmenes, el detalle de escaneo y el Explorador multimedia compara la carpeta elegida y sus subcarpetas con el inventario activo permitido. Cada grupo exige una copia de referencia y al menos dos archivos con SHA-256 vigente. Las copias de referencia aparecen primero. La consulta indica la cobertura disponible y no inicia trabajos multimedia.

En las tarjetas de escaneos se separa el progreso histórico del inventario actual. «Inventario parcial» indica que solo hay cobertura de parte del árbol. Los indicadores cuentan las carpetas registradas sin duplicar rutas compartidas por varias bibliotecas.

Resúmenes de escaneo y detalle de carpetas. Los indicadores de inventario, SHA-256, EXIF y análisis visual se consultan por ruta normalizada en la generación activa, sin escribir en las tablas de escaneos. El resumen incluye las subcarpetas inventariadas y el detalle cuenta solo archivos directos. Si varias bibliotecas contienen la misma ruta se usa el inventario completo más reciente.

En Trabajos, el análisis visual distingue imágenes revisadas y pendientes. El total revisado incluye imágenes analizadas, resultados reutilizados y errores, que se muestran por separado.

Ausencias confirmadas. Al activar un inventario completo, los archivos multimedia de la generación anterior que faltan en el ámbito revisado quedan ausentes, incluidas las carpetas desaparecidas. Se conservan SHA-256, EXIF, análisis visual y decisiones manuales sin purga automática. Al reaparecer en la misma ruta se calcula el SHA-256 y solo se recuperan resultados compatibles con el contenido verificado. Las decisiones permanecen vinculadas al archivo y al hash. Un fallo de acceso o una desconexión detectada antes de la activación mantiene el inventario previo. Diez pruebas focalizadas superadas con datos temporales.

Actualización incremental. SHA-256 confirma hasta 200 resultados vigentes consecutivos por transacción tras validar las rutas y comprobar tamaño y fecha. EXIF consulta resultados de otras copias solo si falta un resultado local compatible. Trabajos distingue archivos revisados, resultados reutilizados, cálculos o lecturas y errores. La verificación forzada sigue disponible.

Actualización de «Archivos y carpetas». SQLite guarda hasta 500 archivos por lote y confirma el último lote junto con el avance de la carpeta. Se mantiene la renovación a los 30 segundos durante la enumeración. En una segunda generación temporal de 33 carpetas y 2.304 archivos, las llamadas a SQLite bajaron de 3.203 a 771 y el tiempo de 1,048 a 0,791 s. Seis pruebas focalizadas superadas.

En Resumen, «Buscar cambios» compara el ámbito seleccionado con el último inventario completo sin modificarlo. Muestra altas, diferencias de tamaño o fecha y rutas ausentes, con hasta 20 ejemplos por grupo. Los resultados ofrecen acceso a «Actualizar inventario» en Configuración → Archivos y carpetas, a la reanudación del trabajo pendiente o a Trabajos según el estado.

La búsqueda comprueba los directorios superiores una vez al inicio y cada subcarpeta antes de abrirla. En bibliotecas completas consulta los archivos por generación. Con 121 carpetas y 1.200 archivos temporales, la mediana de tres consultas pasó de 261 a 55 ms.
>
> **Versión:** 2.0.0-dev

## Resumen del inventario multimedia (16/12/2026)

La pantalla calcula los estados y el total de imágenes en una sola petición por lotes de 4096 entradas del manifiesto activo. Explica la cobertura de cada proceso. El servidor entrega primero los totales y comunica el avance por lotes. La primera lectura de totales en las cuatro bibliotecas tardó entre 0,03 y 1,03 s en el servicio local. Los porcentajes finales requieren completar la consulta. Al volver al mismo ámbito se reutiliza el resultado durante un minuto si los trabajos no han cambiado.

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

**Metodología de desarrollo:** resolver conjuntamente diagnóstico, diseño e implementación cuando sea viable, reutilizando el código y resolviendo con autonomía las decisiones menores. Priorizar validación manual desde la aplicación e informes breves. Reservar pruebas automatizadas para operaciones críticas, persistencia, migraciones, concurrencia y protección de datos. Evitar repetir pruebas ya superadas y preparar entornos complejos sin necesidad. El despliegue SHA agrupa 3E.3.2C.1, 3E.3.2C.2 y 3E.3.2C.3 en una actuación técnica, con validación funcional final por el propietario.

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

### Checkpoint 3D publicado en GitHub

El commit `3b6a83e0c58e34f3efd6881a954bc92fbc29f055` publicó los 35 archivos autorizados en `origin/feature/multimedia-folder-inventory`. Se verificó que el HEAD local, la referencia de seguimiento y la rama anunciada por GitHub coincidían.

Los futuros checkpoints expresamente autorizados incluyen la creación del commit, el push normal a GitHub y la verificación de que el HEAD local y el de la rama remota coinciden.

- Documentación y configuración: `AGENTS.md`, `ESTADO_PROYECTO.md`, `config.py` y `.gitignore`.
- Aplicación: `app/__init__.py`, `app/models/__init__.py`, `app/models/database.py`, `app/models/multimedia.py`, `app/routes/photos.py` y `app/routes/tables.py`. De `app/routes/maintenance.py` se incluyen únicamente las protecciones de las tablas de metadatos.
- Servicios en `app/services/`: `duplicate_review.py`, `multimedia_folder_discovery.py`, `multimedia_indexer.py`, `multimedia_inventory_reset.py`, `multimedia_metadata.py`, `multimedia_metadata_jobs.py`, `multimedia_metadata_view.py`, `multimedia_metadata_worker.py`, `multimedia_operation_lock.py` y `multimedia_worker_process.py`.
- Interfaz: `app/static/js/multimedia_inventory.js`, `app/static/js/multimedia_metadata.js`, `app/templates/photos/inventory.html`, `app/templates/photos/metadata_detail.html` y `app/templates/photos/metadata_panel.html`. El tema global de `app/static/css/style.css` y las plantillas de gestión genérica de registros quedan fuera.
- Esquema y diagnóstico: `migrations/add_multimedia_metadata.py`, `migrations/add_multimedia_metadata_workers.py`, `migrations/drop_multimedia_file_metadata_columns.py` y `scripts/diagnostico_exiftool.py`.
- Pruebas en `tests/`: `test_duplicate_review.py`, `test_multimedia_folder_discovery.py`, `test_multimedia_indexer.py`, `test_multimedia_file_metadata_schema.py` y `test_multimedia_metadata.py`. `test_maintenance_tables.py` acompaña la gestión genérica de registros y su vía de vaciado, que quedan fuera.

Excluir `benchmark-3D.6.1-fuentes.zip`, los artefactos temporales del benchmark, bases SQLite y sus archivos auxiliares, `data/import_reports/`, `logs/`, `app/services/logs/` y archivos generados como `__pycache__/`.

### Etapa 3E.1 · Diseño del Explorador multimedia

Diseño completado sobre `3b6a83e0c58e34f3efd6881a954bc92fbc29f055`. La etapa 4 de identificación física de discos queda aplazada por decisión del propietario. El explorador será una pantalla de consulta separada del Inventario multimedia, que seguirá siendo la pantalla de ejecución de trabajos.

#### Reutilización y contrato de datos

| Componente actual | Uso propuesto |
|---|---|
| `multimedia_discovery_sources.py` | Reutilizar el contrato de generación activa completada, versión del manifiesto y selección por raíz. `_completed_discovery()` carga y valida el árbol entero, así que la navegación usará consultas acotadas y dejará la auditoría completa en los puntos de promoción y análisis. |
| `multimedia_metadata_view.py` y `photos/metadata_detail.html` | Compartir la regla de vigencia y la presentación de fechas, equipo, vídeo, audio y GPS. Llevar al panel los fragmentos de presentación reutilizables y conservar la página individual. Añadir la comprobación de SHA y ámbito donde corresponda. |
| `multimedia_indexer.py`, `duplicate_review.py` y `visual_hashing.py` | Reutilizar la validación del digest, las decisiones asociadas a archivo y SHA, la agrupación exacta y la versión de hashes visuales. Consultar disponibilidad persistida en el árbol, evitando las sondas al dispositivo que usa la revisión actual. |
| Miniaturas de `duplicate_review.py` | Compartir decodificación Pillow/rawpy, orientación EXIF, JPEG y escritura atómica. La función actual exige un registro SHA y comprueba el original antes de consultar la caché. Separar lectura de caché, validación del original y generación, manteniendo el adaptador de duplicados. |
| `base.html` y pantallas de inventario | Añadir «Explorador multimedia» en el menú de Fotos y reutilizar la estructura Bootstrap, el árbol y los patrones de selección cuando puedan desacoplarse de los trabajos. Mantener el controlador de consulta separado del sondeo de trabajos. |

El conjunto base parte de `multimedia_root.active_generation`, su trabajo completado compatible, `multimedia_folder` y `multimedia_discovered_file`. Las uniones opcionales usan la ruta normalizada para `multimedia_file` y `multimedia_metadata`, y el identificador de inventario más el digest para `multimedia_duplicate_review`. Los archivos sin análisis siguen visibles. El tipo «otros» representa entradas cuyo `media_type` es nulo. La disponibilidad se muestra como último estado conocido con su fecha, incluso con la unidad desconectada. Una raíz sin manifiesto activo muestra el estado de cobertura sin exponer archivos candidatos.

- **SHA vigente** si hay digest válido, estado indexado y tamaño y mtime compatibles con la entrada activa. Los indicadores describen consistencia con el manifiesto y pueden quedar obsoletos entre descubrimientos. Los errores se presentan por separado.
- **Metadatos vigentes** si son embebidos, corresponden al perfil vigente, coinciden en ruta, tamaño y mtime y carecen de contradicciones con el manifiesto. El digest guardado debe concordar con un SHA vigente para afirmar su asociación. Si los metadatos carecen de digest, pueden mostrarse como observación compatible sin rellenar ese digest. Distinguir `no_metadata` de pendiente, incompatible y error.
- **Visual vigente** si el trabajo figura correctamente analizado, su versión es la actual, hay pHash/dHash y la firma guardada concuerda al menos con el tamaño y mtime del manifiesto. La firma incluye datos de identidad que el manifiesto no conserva. Mostrar vigencia respecto a la observación persistida y mantener la invalidación por cambios y la comprobación completa en el analizador.
- **Raíces solapadas** mantienen su árbol propio. En resultados globales deduplicar por ruta normalizada antes de filtrar, contar o agrupar. Si varias raíces cubren una ruta, elegir la observación válida más reciente con desempate estable por especificidad de raíz y por ID. Si las observaciones activas discrepan, mostrar el conflicto y ocultar los resultados derivados incompatibles hasta reconciliarlo. Rutas diferentes con igual SHA permanecen como copias independientes. Aplicar las restricciones de acceso antes de deduplicar o contar.

#### Pantalla y consultas

Árbol lateral de raíces y carpetas con expansión diferida, ruta de navegación, selector Listado/Galería/Mapa y panel de propiedades compartido. La búsqueda por nombre, los filtros de tipo y estado de SHA/metadatos/visual, la carpeta y la opción de incluir descendientes se mantienen al cambiar de modo. Mantener la selección por identificador de entrada y generación, e indicar cuando queda fuera de los filtros. En el listado, columnas ordenables de nombre, tipo, extensión, tamaño, modificación y cobertura. En galería, cuadrícula progresiva con tamaño ajustable por CSS, indicadores de tipo, SHA, EXIF y GPS, y estados pendiente, disponible y no generable. El original se ofrece mediante una acción explícita que valida acceso y disponibilidad al solicitarlo.

Rutas propuestas bajo `/photos`, con página `GET /explorer` y API `/api/explorer`:

| Lectura | Alcance y proyección |
|---|---|
| `GET /roots`, `GET /folders/{id}/children` | Raíces y siguiente nivel paginado. Índice raíz/generación/padre. Incluir si tiene hijos, fecha, disponibilidad conocida y contadores directos ya persistidos. |
| `GET /folders/{id}/summary` | Migas por ancestros y agregación directa y acumulada por tipo mediante CTE recursiva acotada a raíz y generación, salvo descubrimiento no recursivo. Sumar tamaños conocidos e indicar cuántos faltan. Contar cobertura SHA y metadatos sobre multimedia y visual sobre imágenes elegibles. Separar error, pendiente e incompatible. |
| `GET /files` | Carpeta o ámbito global autorizado, descendientes opcionales, búsqueda literal escapada y filtros comunes. Orden mediante lista permitida y desempate por ID o ruta canónica. Cursor que incluye ámbito, generaciones y valores de orden; tamaño inicial propuesto de 50 y máximo de 100. Proyectar columnas cortas y banderas; recuento en consulta aparte cuando se necesite. |
| `GET /files/{id}` | Propiedades individuales: nombre, ruta, extensión, tamaño, fechas disponibles, SHA completo, dimensiones, captura, equipo, GPS, vídeo/audio, pHash/dHash, recuento y enlace a duplicados exactos, decisión y diagnóstico. Cargar el JSON y las advertencias solo aquí cuando se necesiten. |
| `GET /files/{id}/thumbnail` | Devolver exclusivamente la imagen ya disponible en caché o su estado. Generación explícita de un archivo o lote por una API de trabajos independiente en 3E.6. |
| `GET /map` | La misma selección y filtros, con bbox, zoom y límite. Proyectar puntos o agrupaciones y consultar la ficha al seleccionar un resultado. |

Cada petición usa una instantánea corta de SQLite y verifica que identificadores y generaciones pertenecen al ámbito permitido. Si la generación cambia entre páginas, devolver 409 y reiniciar la página o reseleccionar la misma ruta si sigue presente. Ninguna consulta ordinaria hace `stat` de originales ni ejecuta descubrimiento, SHA, ExifTool o decodificación. Evitar N+1, JOIN de todos los campos y JSON en listas. Los índices actuales cubren hijos, archivos por carpeta y generación, ruta en inventario, SHA y ruta/origen en metadatos. 3E.2 parte sin migración. Usar `EXPLAIN QUERY PLAN` y SQLite con fixtures grandes antes de añadir, por ejemplo, un índice de orden por carpeta/nombre o de latitud para GPS procesado. La búsqueda de subcadenas puede requerir recorrer el ámbito; valorar FTS solo si las mediciones lo justifican.

#### Miniaturas locales

Propuesta inicial de JPEG de hasta 320 px en el lado mayor, sin ampliar originales pequeños, con orientación corregida, fondo definido para transparencias y sin EXIF/GPS en el resultado. Pillow 10.0.1 local declara JPEG, PNG, TIFF y WebP. rawpy está instalado y permite intentar miniaturas RAW embebidas sin revelar el RAW completo. ExifTool está disponible en la ruta configurada y es candidato a extraer previsualizaciones RAW y portadas compatibles; comprobar cada formato con fixtures autorizados en su etapa. Para HEIC/HEIF, probar primero una previsualización embebida compatible. `pillow_heif` no está instalado. Para vídeo, FFmpeg/FFprobe serían opcionales para un fotograma determinista y acotado y para portadas de audio que ExifTool no extraiga. No se encontraron en PATH. Los formatos sin capacidad disponible muestran un estado explícito.

La caché vive en disco local. Usar una huella de ruta normalizada, tamaño, mtime y perfil de salida para localizar la copia anterior a SHA; ese identificador es una referencia de observación, no una prueba de contenido. Consultarlo desde el manifiesto activo y servir el fichero sin abrir el original. Bloquear resultados cuando el manifiesto detecte cambios o conflictos. Si se incorpora un SHA más tarde, conservar la copia por ruta que aún corresponde a esa observación, sin promoverla automáticamente a una clave de contenido. Usar claves compartidas por SHA y perfil solo cuando el digest esté vinculado de forma fiable a los bytes usados para generar la imagen. Versionar tamaño, formato, orientación, política de fotograma o portada y cambios de decodificación relevantes. La caché actual se puede reutilizar en su perfil anterior si se reproduce la clave exacta a partir de un inventario compatible; mantener separado el perfil antiguo de 320 × 240.

Generar bajo demanda mediante una cola explícita y limitada a tarjetas visibles, o mediante un lote manual de carpeta. Validar ruta y ausencia de enlaces/junctions, abrir solo para lectura y comprobar la firma antes y después. Aplicar límites de píxeles, memoria, tiempo, tamaño de salida y concurrencia por volumen. Publicar mediante archivo temporal y renombrado atómico; deduplicar solicitudes por clave, registrar fallos acotados y reintentar después de cambios o reconexión. Para lotes grandes, el worker independiente necesita estado y checkpoint persistentes con lease y reanudación; evaluar una cola mínima propia de la caché en 3E.6. Los resultados binarios quedan fuera de SQLite. Limpiar por presupuesto y antigüedad de uso, evitando archivos en generación, con operación separada del inventario y los originales.

Estimación orientativa, sin generar imágenes: con 15–50 KiB por JPEG de 320 px, 10.000 miniaturas ocuparían 146–488 MiB y 100.000 ocuparían 1,43–4,77 GiB, más estructura del sistema de archivos. A modo de dimensionamiento, 50–250 ms por imagen serían 8–42 minutos para 10.000 imágenes con un ejecutor; un vídeo de 0,5–3 s por fotograma solicitado supondría 1 h 23 min–8 h 20 min para 10.000 vídeos. Son supuestos, no mediciones. Empezar con un ejecutor y medir separadamente JPEG, RAW y vídeo antes de elegir concurrencia y cuota.

#### GPS y privacidad

Nivel A: mostrar la coordenada individual vigente y seleccionar su ubicación cuando haya mapa. Nivel B: limitar el mapa a la carpeta y, opcionalmente, sus descendientes. Nivel C: aplicar ámbito global autorizado y desduplicación por ruta. Admitir latitudes y longitudes finitas dentro de rango, incluidos ceros válidos; excluir valores ausentes e incompatibles. Validar bbox y zoom, tratar el cruce del antimeridiano y agrupar en el servidor por celdas según el zoom. Limitar respuestas y pedir más detalle al acercar. Vincular selecciones y miniaturas locales a los marcadores. Las coordenadas salen de SQLite incluso con discos desconectados.

Leaflet es una opción para interacción y capas, con activos locales si se aprueba su incorporación. OpenStreetMap o un proveedor compatible son candidatos a fondo opcional. Antes de integrarlos, revisar condiciones actuales, atribución visible, límites de uso y reglas de caché del proveedor elegido. Las solicitudes de teselas revelan la región consultada y la IP, aunque no se envíen los puntos del inventario. Mantener el fondo externo desactivado por defecto y requerir autorización antes de usarlo. Sin Internet, mostrar puntos sobre una superficie neutra o un fondo local expresamente autorizado. No registrar coordenadas en telemetría ni enviar lotes de puntos a terceros. La geocodificación inversa queda aplazada.

#### Entregas y validación previstas

| Etapa | Entrega |
|---|---|
| 3E.1 | Análisis y diseño documentados. |
| 3E.2 / 3E.3 | Consultas y API / pantalla con árbol y listado paginados. Primer checkpoint propuesto tras probar la navegación en pantalla. |
| 3E.4 / 3E.5 | Panel de propiedades / búsqueda, filtros y orden. Checkpoint de explorador de consulta completo. |
| 3E.6 / 3E.7 | Motor, caché y trabajos / galería. Checkpoint con caché consultable sin original. |
| 3E.8 / 3E.9 | GPS individual / mapas de carpeta y global. Checkpoint al completar el flujo de mapas. |
| 3E.10 | Validación integral y checkpoint final de 3E. |

Cada checkpoint requerirá autorización expresa e incluirá commit, push normal y verificación de GitHub. Casos de prueba previstos: promoción concurrente y cursores caducados; candidata incompleta; raíces solapadas compatibles y contradictorias; otros tipos y tamaños desconocidos; unidad desconectada con y sin caché; resultados incompatibles y decisiones por digest; límites y orden estable; cero lecturas físicas al consultar; generación concurrente, cambio durante la lectura, permisos, reanudación y limpieza; RAW sin preview, HEIC y vídeo sin decodificador; GPS cero, límites, antimeridiano, agrupaciones, ausencia de red y ausencia de peticiones externas por defecto.

Archivos previsiblemente afectados: `app/routes/photos.py`, `app/templates/base.html`, nuevas plantillas de explorador y sus scripts en `app/static/js/`, `app/templates/photos/metadata_detail.html`, `app/services/multimedia_metadata_view.py`, `app/services/duplicate_review.py` y nuevos servicios de consultas y miniaturas, además de `config.py` y pruebas focalizadas. Modelos y migraciones se valorarían solo por el estado de cola recuperable o índices medidos. Requieren autorización el inicio de 3E.2, la incorporación de Leaflet o decodificadores, el uso de cartografía externa o local y cualquier ampliación de esquema. En 3E.1 solo se realizó revisión de código y comprobación local de capacidades del entorno.

### Etapa 3E.2 · API de consulta del Explorador multimedia

Implementada sobre el checkpoint 3D. La API lee SQLite dentro de una transacción por petición. Selecciona la generación activa cuyo trabajo se completó con manifiesto v1 y carpeta raíz válida. Se apoya en la validación previa a la promoción. Las consultas de navegación no repasan el manifiesto entero ni verifican físicamente los originales. El ámbito de acceso son las raíces registradas, conforme al inventario actual. No hubo migración ni índices nuevos.

Todos los endpoints son `GET` bajo `/photos/api/explorer`:

| Ruta | Parámetros y respuesta |
|---|---|
| `/roots` | `items` con raíz, etiqueta, disponibilidad conocida, última comprobación, fecha de descubrimiento, generación activa y `folder_id` si hay inventario consultable. |
| `/folders/{id}/children` | `root_id` y `generation` opcionales para acotar. `limit` y `cursor` para paginar. Responde con hijos directos, contadores persistidos y `next_cursor`. |
| `/folders/{id}/summary` | `root_id` y `generation` opcionales. Devuelve carpeta, raíz, migas, valores `direct` y `accumulated` con archivos, subcarpetas, tamaños conocidos y recuentos por tipo y estado de análisis. |
| `/files` | Ámbito global si se omite `folder_id`. Con carpeta permite `root_id`, `generation` y `descendants=0\|1`. Filtros `q` literal, `type=image\|video\|audio\|other`, `sha`, `metadata` y `visual`. Orden `sort=name\|extension\|type\|size\|modified\|sha\|metadata\|visual`, `direction=asc\|desc`, `limit` y `cursor`. Responde con `items` y `next_cursor`. |
| `/files/{id}` | `root_id`, `generation`, `folder_id` y `descendants` opcionales. Devuelve un objeto con datos almacenados, errores, propiedades vigentes y revisión de duplicados. |

`limit` usa 50 por defecto y admite hasta 100. Estados de análisis: `pending`, `current`, `no_metadata`, `outdated`, `error` y `not_applicable`, según el análisis. El cursor firmado vincula filtros, orden, ámbito y las generaciones activas que pueden aportar conflictos. El desempate usa el ID de la entrada y los valores nulos quedan al final. `400 invalid_parameters` identifica un parámetro o cursor inválido, `404 not_found` una entrada ajena al ámbito, y `409 generation_changed` indica que se debe recargar el ámbito o reiniciar la paginación. Los datos pueden cambiar por nuevos análisis dentro de la misma generación, de modo que conviene reiniciar la lista al actualizar filtros basados en resultados. La búsqueda y el orden sin distinción de mayúsculas usan el comportamiento de SQLite, sin colación Unicode adicional.

Ejemplo de listado, extracto de los campos:

```json
{
  "items": [{
    "id": 31, "root_id": 1, "generation": 4, "folder_id": 8,
    "name": "foto.jpg", "path": "c:\\fotos\\foto.jpg", "extension": ".jpg",
    "media_type": "image", "size_bytes": 2048, "modified_at": "2026-03-15T10:00:00+00:00",
    "captured_at": "2026-03-15T10:55:00", "width": 320, "height": 240,
    "sha_state": "current", "metadata_state": "current", "visual_state": "pending",
    "has_gps": true, "conflict": false
  }],
  "next_cursor": null
}
```

Ejemplo de detalle, extracto:

```json
{
  "id": 31, "availability": "offline", "has_gps": true,
  "sha": {
    "digest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "indexed_at": "2026-03-16T10:00:00", "error": null
  },
  "metadata": {
    "camera_make": "Ejemplo", "lens_model": "35 mm", "iso": 100,
    "latitude": 40.4, "longitude": -3.7, "warning_count": 1
  },
  "visual": {"phash": null, "dhash": null, "version": null, "analyzed_at": null, "error": null},
  "duplicates": {"file_count": 2, "has_duplicates": true, "decision": "keep"}
}
```

El resumen agrega por tipo y estado mediante una CTE de descendientes. El listado global selecciona una observación activa por ruta antes de aplicar filtros y oculta los resultados incompatibles si las raíces discrepan. El detalle reutiliza la consulta individual y los estados de metadatos, además de los predicados de SHA exacto y decisión de la revisión. El recuento de copias se limita a manifiestos activos compatibles. El enlace de revisión abre el servicio existente, que conserva su propio ámbito y comportamiento. El JSON EXIF se carga solo en el detalle. El mapa y las miniaturas mantienen sus etapas posteriores.

Validación focalizada sobre SQLite temporal: cuatro pruebas de API y tres de regresión de servicios compartidos. Se comprobó que la lista global usa dos consultas SELECT tanto con límite de 1 como de 50, más la apertura de la transacción, y que excluye el payload de metadatos. `EXPLAIN QUERY PLAN` mostró uso del índice de carpeta padre, del índice de archivos por generación/carpeta y de los índices únicos de ruta y ruta/origen para las uniones. La selección global por ruta puede necesitar ordenar muchas entradas; queda por medir con inventarios grandes. La firma visual solo permite contrastar tamaño y mtime del manifiesto offline.

Para 3E.3, el consumidor podrá partir de `folder_id` de cada raíz, expandir con `children` y conservar `root_id`, `generation` y `next_cursor`. Si recibe 409, deberá recargar la raíz y desechar la selección o el cursor anterior. La interfaz queda pendiente de autorización.

### Etapa 3E.3 · Pantalla del Explorador multimedia

Implementada en **Fotos → Explorador multimedia** (`/photos/explorer`). El menú distingue Inventario multimedia, Explorador multimedia y Duplicados multimedia. La pantalla inicia en la primera raíz con manifiesto consultable, carga ramas al desplegarlas y conserva las ramas cargadas hasta cambiar de generación. Muestra disponibilidad conocida, migas de navegación, resumen directo y acumulado, y listado con o sin descendientes. Las páginas de 50 archivos usan el cursor del servidor. La selección presenta nombre, ruta, tamaño y disponibilidad, y conserva identificadores de archivo, raíz y generación para 3E.4.

La interfaz reutiliza los cinco endpoints GET de 3E.2. Cancela o descarta resultados de solicitudes obsoletas, ofrece reintentos por sección y renueva el árbol y los cursores tras un 409. Intenta recuperar la carpeta por su ruta relativa y usa el ancestro disponible si la carpeta desapareció. Los datos se insertan como texto y la pantalla usa CSS y JavaScript propios.

Se corrigieron dos defectos del backend detectados al conectar la pantalla. Las comprobaciones de solapamiento buscan por la clave indexada de raíz, generación y ruta, evitando recorridos repetidos del manifiesto ajeno. Si el ámbito indicado ha cambiado de generación y la fila anterior ya se eliminó, la API devuelve el 409 previsto en el contrato. La forma de las respuestas y el esquema se conservan.

**Validación técnica:** cuatro pruebas focalizadas pasaron en SQLite temporal y Edge headless completó 13 aserciones con el backend real y datos de prueba. Se verificaron carga diferida y contracción del árbol, navegación con raíz offline, paginación, selección, cambio de descendientes, errores HTTP y de conexión, respuestas tardías y recuperación de generación tras eliminar la carpeta anterior. El primer intento headless falló por el entorno gráfico de Windows y se repitió con un perfil temporal. La sintaxis de Python, la ejecución del JavaScript en Edge y `git diff --check` pasaron.

La inspección de la base habitual se hizo con SQLite en modo de solo lectura y sin pasar por la inicialización de la aplicación. La API respondió 200 en raíces, hijos, resumen, listado y detalle de las dos raíces activas. Sus resúmenes tardaron aproximadamente 0,9 y 3,0 segundos en esa comprobación. La base conserva las seis columnas antiguas de `multimedia_file`, compatibles con esta consulta. Para revisar el explorador no hace falta vaciar ni adaptar el inventario. La navegación solo lee datos persistidos. El arranque normal de Flask conserva sus rutinas habituales de inicialización.

**Validación del propietario pendiente:** si la aplicación no está arrancada, usar `.\.venv\Scripts\python.exe run.py` desde el proyecto. Abrir **Fotos → Explorador multimedia** o `http://127.0.0.1:5000/photos/explorer`. Desplegar una raíz, elegir una subcarpeta y volver por las migas. Comparar directos y acumulados al incluir subcarpetas, avanzar y retroceder en una carpeta con más de 50 archivos, y seleccionar un archivo para ver su resumen. Si hay una raíz marcada como desconectada con manifiesto activo, comprobar que sus datos siguen visibles. La validación queda abierta hasta la confirmación del propietario.

### Etapa 3E.3.1 · Usabilidad del Explorador multimedia

El propietario dio por superadas 11 de las 12 comprobaciones visuales de 3E.3. Las funciones revisadas pasaron. La comprobación pendiente corresponde a la distribución de la pantalla.

El árbol usa filas compactas, sangría, iconos de carpeta abierta y cerrada, nombres truncados con el valor completo al pasar el puntero y resaltado de selección. El panel tiene desplazamiento independiente y empieza en 280 px. El separador permite ajustar el ancho con el puntero o las flechas del teclado. El ancho se recuerda en el navegador y el árbol se puede ocultar y recuperar.

El resumen arranca compacto con valores directos y acumulados. El control de detalle muestra el desglose con los datos ya cargados, sin otra petición. El listado ocupa el espacio disponible, tiene cabecera fija y desplazamiento dentro de su panel. Se puede seleccionar pulsando cualquier celda de una fila o activando su nombre con el teclado. La paginación de 50 archivos queda visible bajo el listado mientras se desplaza la tabla.

Los cambios se limitan a la plantilla, el CSS y el JavaScript del explorador. Se conservan el backend de solo lectura y la planificación de 3E.4 y siguientes.

Edge headless pasó 23 comprobaciones por resolución con SQLite temporal, a 1920 × 1080 y 2560 × 1440 de área visible. Se verificaron la persistencia tras recargar, el puntero simulado y el teclado, el resumen sin peticiones adicionales, la cabecera fija y la paginación, y la ausencia de desplazamiento horizontal en toda la página. La ejecución del JavaScript y `git diff --check` pasaron.

**Comprobación del propietario pendiente:** abrir **Fotos → Explorador multimedia**, desplegar una raíz y seleccionar una carpeta. Arrastrar el separador, recargar la página y comprobar que el ancho se conserva. Ocultar y mostrar el árbol, abrir y cerrar el resumen detallado, y desplazarse por el listado para comprobar que la cabecera y la paginación permanecen a la vista. Pulsar una celda fuera del nombre para seleccionar un archivo y probar **Anterior** y **Siguiente** en una carpeta con más de 50 archivos.

### Etapa 3E.3.2 · Diagnóstico del Inventario multimedia

Diagnóstico del 3 de diciembre de 2026 sobre la raíz Familiares. Solo se consultaron código, registros existentes, identidad de procesos y SQLite en modo `ro` y `query_only`, con esperas y ejecución acotadas. El trabajo real de metadatos siguió activo. Las horas siguientes son de Europe/Madrid.

**A · SHA automático.** El descubrimiento #2 terminó a las 15:16:09 y dejó activa la generación 1 con manifiesto v1, 2.272 carpetas y 162.962 archivos. El trabajo SHA #2 quedó vinculado al descubrimiento, con cálculo forzado desactivado y sin `automatic_sha_error`. A las 16:18:09 arrancó como hilo de Flask en el PID 113952. A las 16:18:11 el PID 139412 registró `worker_lost`. A las 16:18:33 el PID original todavía registró `reading_manifest` y persistió el heartbeat y los 159.023 archivos previstos. El PID 113952 aún correspondía al lanzador Flask al comprobarlo.

La causa inmediata fue una recuperación desde otro proceso. `recover_expired_index_jobs()` consulta un registro de hilos en memoria local y permite marcar un trabajo `running` como interrumpido aunque otro proceso lo esté ejecutando. La excepción por lease vigente solo cubre solicitudes automáticas pendientes. La preparación del hilo original pudo actualizar fase y heartbeat después de la interrupción. SQLite mostró `status=interrupted`, `phase=reading_manifest`, PID y lease nulos, 0 calculados, 0 reutilizados, 0 errores y sin error persistido ni fecha de fin. La interfaz refleja el estado persistido, que contiene datos de dos transiciones. Falta la traza de arranque o de peticiones del PID 139412 para distinguir si disparó la recuperación el arranque de Flask o una consulta de historial/progreso. El uso del recargador en `run.py` es una hipótesis, no una causa probada.

El despacho automático puede continuar tras la promoción desde el supervisor del descubrimiento o recuperarse al arrancar Flask. El SHA #2 llegó a arrancar y validar su alcance. No hay evidencia de un fallo de lanzamiento de Windows, una excepción SQLite del SHA o incompatibilidad con las seis columnas antiguas, que son anulables. El trabajo de metadatos #1 arrancó después, a las 16:52:43. En la lectura diagnóstica solo quedaba su bloqueo. La coincidencia de raíz y generación no explica la interrupción anterior.

**B · Cobertura y listado.** El progreso de metadatos consulta el trabajo activo aproximadamente cada tres segundos. Los resultados, checkpoints y contadores se confirman juntos por lote, con tamaño configurado de 25. La cobertura, su fecha y el listado de 20 filas se obtienen de otro endpoint. Mientras hay un trabajo activo, ese endpoint se vuelve a pedir al cambiar de página, pulsar **Actualizar cobertura** o invalidar el resumen. También se solicita al detectar el final. El 0 % observado correspondía al último resumen pintado. En la muestra de las 17:11:54, el trabajo persistía 11.775 procesados, 11.773 extraídos, 2 errores, 2.987 advertencias, 0 reutilizados y 0 sin metadatos. Cinco checkpoints recientes tenían metadatos compatibles de perfil 1 registrados en la generación activa, aun sin SHA.

Una advertencia de ExifTool puede acompañar un resultado válido y su contador suma avisos, no archivos fallidos. Los errores se registran como resultado de fallo. `no_metadata` significa que el archivo se pudo procesar sin encontrar datos relevantes y cuenta como cubierto. El resumen actual valida el alcance, construye una CTE de carpetas, une por ruta/origen, agrupa estados y calcula máximos, aparte de leer la página con `OFFSET`. El plan usa los índices de carpetas, manifiesto y metadatos y una agrupación temporal. Es una agregación del alcance completo de 159.023 entradas multimedia más la validación del manifiesto. Se comprobó el plan sin ejecutar la agregación completa sobre el worker activo.

**C · Acciones actuales**

| Acción | Acceso y alcance | SHA y efectos |
|---|---|---|
| Registrar carpeta | Comprueba físicamente la carpeta mediante el explorador aislado. Registra la raíz o actualiza etiqueta, tipo e inclusión de subcarpetas. | No crea generación ni SHA por sí misma. La selección posterior puede consultar y reconciliar un trabajo existente. No cambia decisiones. |
| Actualizar inventario | Con una raíz registrada y manifiesto activo, inicia descubrimiento físico y crea una generación candidata. Se promueve solo si es válida. Una selección en subcarpeta actualiza la raíz registrada para conservar cobertura. | Automático solicita SHA del ámbito sin forzar; manual deja el SHA para una acción posterior. Al promover puede desactualizar metadatos de archivos cambiados o ausentes, marcar ausencias confirmadas y retirar las decisiones ligadas a esas ausencias. |
| Reutilizar inventario | Selecciona la carpeta del manifiesto activo en Análisis y refresca paneles. No repite el descubrimiento; algunas consultas del panel validan físicamente la carpeta seleccionada. | No crea generación ni SHA por sí misma y desmarca el recálculo. No aplica el selector automático del descubrimiento. El historial y algunos GET pueden ejecutar recuperación de trabajos. |
| Verificación completa | Crea y promueve una generación mediante el mismo descubrimiento físico, conservando el ámbito de verificación. | En automático lanza SHA forzado del ámbito; en manual ofrece preparar el recálculo forzado y sigue requiriendo inicio explícito. Además de los efectos de promoción, SHA puede invalidar visual, metadatos y decisiones incompatibles. |

El primer descubrimiento se etiqueta **Descubrir** hasta que haya manifiesto activo. Descubrimiento y análisis respetan bloqueos de ámbitos solapados, con las limitaciones de recuperación diagnosticadas. Conviene distinguir «Actualizar descubrimiento», «Usar manifiesto existente» y «Redescubrir y verificar SHA-256», mostrando el alcance y cuándo se iniciará el cálculo.

**D · Historial SyncFolders.** El registro de descubrimiento y el manifiesto activo contienen `.syncfolders history`. En 116 carpetas del subárbol se almacenaron 785 archivos, 713 multimedia y 2.752.528.413 bytes, aproximadamente 2,56 GiB, con todos los tamaños disponibles. El recuento acotado por raíz, generación y prefijo utilizó el índice de ruta. El nombre no figura en las exclusiones actuales. Estas entradas están dentro del alcance del trabajo. Decidir más adelante si conviene excluirlas, globalmente o por raíz, según el uso de esas copias.

**E · Correcciones propuestas.** Priorizar la propiedad persistida del worker SHA mediante PID, identidad de arranque y lease, o reutilizar el patrón de proceso independiente de metadatos. Cercar cada transición, incluida la preparación, por token y estado, y registrar motivo, proceso propietario y origen de la recuperación. Separar GET de observación y recuperación. Validar con dos procesos y un hilo activo en fixtures. Para metadatos, mantener el sondeo liviano de progreso e indicar la fecha de la cobertura. Usar revisiones de lote como señal, refresco de cobertura agrupado o bajo demanda y actualización independiente de la página visible. Diseñar filtros Pendientes, Procesados, Todos y Errores con cursores por generación e ID. Una página de pendientes debe avanzar con un cursor estable aunque archivos se procesen entre consultas. Conciliar incrementalmente solo cuando ámbito, generación y resultado permitan calcular un delta fiable. Los contadores del trabajo por sí solos no son cobertura del inventario. Medir carga y contención en SQLite temporal antes de fijar intervalos.

**F · Rediseño propuesto.** Selector común de raíz y ámbito. Pestañas Resumen, Descubrimiento, SHA-256, Metadatos, Análisis visual, Miniaturas cuando exista el motor y Trabajos. Un centro de trabajos puede adaptar los serializadores, checkpoints, bloqueos y registros existentes, manteniendo los ejecutores actuales. Presentar estado persistido y estado observado, progreso, velocidad, tiempo transcurrido y estimado cuando sea fiable, carpeta actual, última actividad, errores y advertencias. Añadir diagnóstico desplegable y acciones de parada o reanudación por capacidad. Mantener el Explorador multimedia como superficie de consulta. Proponer un traslado del vaciado a mantenimiento protegido con exportación previa de decisiones y reutilización del servicio de vaciado existente.

**G · Pendientes.** Obtener evidencia del disparador concreto del PID 139412 si se conserva el registro de acceso o arranque. Decidir la estrategia de propiedad de SHA, la política de exclusión de SyncFolders, los intervalos y filtros, y la ubicación del vaciado. Priorizar la seguridad de trabajos antes del rediseño. Las correcciones, el rediseño y 3E.4 quedan pendientes de autorización.

### Etapa 3E.3.2A · Diseño del worker SHA-256 independiente

Se recomienda ejecutar un proceso Python por intento de SHA-256. Flask registra y lanza el intento. SQLite conserva la propiedad, el alcance y el progreso. El algoritmo de SHA por bloques y la reconciliación del inventario permanecen en el servicio actual. El nuevo punto de entrada solo inicia el contexto mínimo del worker y el control del intento. El worker debe poder continuar si Flask se reinicia y su entorno de ejecución permite que el hijo sobreviva.

#### Infraestructura reutilizable y cambios mínimos

| Componente | Diseño |
|---|---|
| `multimedia_worker_process.py` | Reutilizar el intérprete compatible con Windows, la identidad de arranque, la comprobación de proceso y la espera. El registro `Popen` es una ayuda local para observar la salida, con SQLite como fuente de propiedad. |
| `multimedia_folder_worker.py` | Reutilizar el patrón de aplicación mínima con URI SQLite y directorio de logs, sin ejecutar el arranque completo, las migraciones ni servicios de recuperación en el hijo. |
| `multimedia_metadata_worker.py` y `multimedia_metadata_jobs.py` | Reutilizar el patrón de arranque con registro previo, comprobación del PID e identidad por el propio hijo, lease y parada cooperativa. Reutilizar los ayudantes compatibles sin acoplar estados SHA a metadatos. SHA no lanza ExifTool ni necesita su contención de hijos. |
| `multimedia_indexer.py` y `multimedia_automatic_sha.py` | Sustituir el lanzador de hilos en los flujos manual y automático. Mantener el manifiesto activo, SHA normal y forzado, validación de originales, invalidación y agrupación existentes. Conservar el vínculo único entre descubrimiento y SHA automático. |
| `multimedia_operation_lock.py` y diario de actividad | Mantener la tabla y los criterios de solapamiento actuales. Registrar propietario, motivo y fase sin divulgar URI, token ni datos de los originales innecesarios. |

El lanzador usa el intérprete existente, argumentos estructurados, entorno con la URI y los ajustes necesarios, stdin cerrado y salida propia en archivo de trabajo acotado. En Windows se debe verificar que el proceso quede desacoplado de la consola y del ciclo del recargador, sin contención dependiente del proceso Flask. Si la política del anfitrión impide sobrevivir a su salida, el intento se recuperará como interrumpido una vez confirmada la terminación. El servidor y el worker comparten código y la misma base. Un reinicio normal con la misma versión es distinto de actualizar código con intentos activos.

#### Estados, propiedad y recuperación

| Estado o condición | Transición |
|---|---|
| `blocked` | Solicitud automática pendiente en el descubrimiento cuando hay un bloqueo incompatible. El despachador la reintenta tras liberación o al reconciliar. Todavía no hay trabajo SHA ni bloqueo propio. |
| `pending` | Trabajo SHA persistido y con bloqueo reservado. La fase distingue espera de lanzador y espera de confirmación de un PID registrado. |
| `running` | El hijo se reconoce como propietario, toma el trabajo y renueva el heartbeat. Un heartbeat vencido con identidad viva se presenta como retrasado y conserva el bloqueo. |
| `stopping` → `stopped` | Un POST registra la petición de parada. El worker la observa durante preparación y entre bloques cuando la lectura devuelve control. Cierra la lectura, conserva el último checkpoint y confirma la parada. En cola se puede detener de inmediato si se demuestra que ningún hijo puede reclamar el intento. |
| `interrupted` | Salida inesperada verificada del proceso o intento abandonado fuera de la ventana de arranque. Puede reanudarse, si la generación y el ámbito siguen activos, con nuevo token de intento. |
| `failed` | Fallo confirmado de lanzamiento, validación o ejecución, con código y diagnóstico acotado. Una identidad no verificable después de registrar PID conserva el bloqueo hasta poder resolverla. |
| `completed` / `completed_with_errors` | Fin confirmado, con recuentos definitivos y liberación del bloqueo en la misma transacción. |

La propiedad se identifica con ID del trabajo, token de intento `scan_token`, PID e identidad de arranque. Las escrituras cortas verifican en SQLite, dentro de la misma transacción, el token, estado, identidad y generación activa antes de persistir, incluidas preparación, heartbeat, hashes, invalidaciones, progreso, parada, errores y cierre. Leer y calcular SHA fuera de las transacciones de escritura. Si falla la comprobación, descartar el resultado y salir sin actualizar filas ni liberar el bloqueo de otro intento. La entrega de un resultado y su checkpoint se confirman juntos. Renovar durante la preparación y entre bloques sin tratar el lease vencido como permiso para sustituir un proceso vivo o de identidad desconocida.

Los GET de SHA, incluida la parte SHA del historial y del estado automático, solo consultarán filas y podrán informar de la identidad observada con el mecanismo de tres resultados: vivo, terminado o no verificable. Los GET compartidos deberán omitir las rutinas de recuperación y usar serialización de lectura. La recuperación de SHA se ejecutará al arrancar el servicio, al recoger un hijo, en acciones POST pertinentes y mediante un ciclo acotado del despachador existente para los pendientes que queden sin supervisor. No depende de pestañas abiertas. La reconciliación verifica fuera de la transacción y vuelve a comprobar token, PID, identidad y estado al consolidar la salida, rotar la propiedad y liberar su bloqueo. Un PID reutilizado no acredita la propiedad anterior. La terminación forzada de un proceso bloqueado queda como acción excepcional, con identidad verificada y autorización aparte.

El análisis visual usa un conjunto `_active_worker_ids` por proceso y su recuperación también puede marcar activos como interrumpidos desde otro Flask. Es susceptible al mismo defecto. Queda identificado para una etapa propia, sin migrar su ejecución en 3E.3.2B.

#### Despacho automático y concurrencia

1. Descubrimiento finaliza, valida el manifiesto y confirma en una transacción la promoción y la intención automática persistida. Si el manifiesto es incompleto, la intención no se despacha.
2. El despachador revalida que la generación siga activa y, en una transacción corta, comprueba los bloqueos, crea o lee el único SHA por descubrimiento y reserva su bloqueo. Si existe conflicto, deja la intención pendiente y la presenta como bloqueada.
3. Un único lanzador reclama la ventana de inicio bajo transacción SQLite. Mantener el registro del PID e identidad asociado al token. El hijo espera un registro que coincida con su propia identidad y, si falta tras el plazo acotado, sale sin leer originales. Si Flask cae antes de registrar al hijo, un intento posterior debe usar otro token. Si cae después, el hijo puede confirmar y continuar.
4. El hijo pasa a `running` mediante actualización condicional y procesa el manifiesto. El arranque siguiente y los supervisores observan el estado persistido. Un intento que ya inició y se interrumpió queda disponible para reanudación explícita. Los pendientes sin inicio confirmado se pueden despachar de forma idempotente.
5. Inicio manual conserva la opción forzada. Usar una clave de idempotencia por acción manual que se mantenga al repetir la misma petición. Una acción nueva tras completar un trabajo puede pedir otra verificación. Si una clave se repite con otros parámetros, devolver conflicto.

Conservar el bloqueo único de SHA, los bloqueos por raíz y la matriz actual de compatibilidad. Verificar los conflictos y la adquisición en la misma transacción de escritura, normalizando el ámbito de bloqueo a la raíz registrada. Descubrimiento y promoción no podrán sustituir la generación mientras SHA conserve el ámbito. Metadatos y visual conservan sus restricciones actuales. El vaciado explícito deberá rechazar SHA registrado como pendiente, ejecutándose, en parada o de identidad incierta mientras tenga bloqueo. Si el inicio o la reanudación apunta a una generación ya sustituida, informar y requerir un nuevo trabajo sobre la activa.

#### Esquema aditivo y reanudación

Reutilizar `worker_pid`, `scan_token`, `heartbeat_at`, `lease_expires_at`, los recuentos y la referencia a raíz, generación y carpeta. Añadir a `multimedia_index_job` identidad de arranque y fecha de petición de parada anulables. Para reanudar desde una frontera real, añadir un cursor compuesto por carpeta e ID de entrada confirmados, y un identificador de pasada estable distinto del token de intento. La iteración actual reordena los archivos por lotes de carpetas. Adoptar un orden estable `(folder_id, id)` compatible con el índice de generación y carpeta y guardar la frontera solo con los resultados del lote. La pasada lógica conserva la marca `last_seen_token` de todo el recorrido al rotar el intento, evitando marcar como ausentes archivos anteriores al cursor. Para deduplicar reinicios y reintentos HTTP manuales, añadir una clave de solicitud anulable con índice único aplicable a valores informados. No se propone tabla de trabajos nueva ni transformar los archivos del inventario.

SHA normal sigue reutilizando registros válidos de acuerdo con el manifiesto. SHA forzado conserva `last_verified_job_id` durante la reanudación de ese mismo trabajo. Mantener separados los recuentos de calculados, reutilizados y errores. Conservar las garantías existentes de lectura por bloques, comprobación de cambios y decisión de conservación compatible. La reconciliación final de ausencias exige recorrido completo, ámbito activo y las condiciones de éxito actuales. Un checkpoint parcial no autoriza marcar ausencias.

Los históricos terminales quedan legibles con los nuevos campos a nulo. Los trabajos anteriores sin cursor deben empezar desde el manifiesto, reutilizando lo que el algoritmo existente pueda confirmar. Resolver cualquier trabajo antiguo que siga activo antes de habilitar los nuevos lanzadores, con verificación de inactividad. El SHA #2 permanece interrumpido, sin reanudación automática. Solo se retomaría explícitamente con generación 1 todavía activa y sin bloqueos, una vez terminados metadatos y verificado su ámbito. Sus cero hashes registrados permiten empezar el recorrido desde el inicio. La migración no necesita eliminar las seis columnas antiguas, vaciar el inventario, ni invalidar manifiestos o metadatos.

#### Plan 3E.3.2B y despliegue

1. Preparar migración aditiva idempotente, propiedad transaccional y cursor. Archivos previstos: `app/models/multimedia.py`, `migrations/`, `app/__init__.py` y `app/services/multimedia_indexer.py`.
2. Integrar entrada de proceso SHA, reutilizar ayudantes de `multimedia_worker_process.py` y la aplicación mínima, y adaptar el despacho automático y `app/routes/photos.py` para inicio, parada, reanudación y GET de solo lectura. Revisar llamadas de coordinación y guardas de vaciado, y ajustar únicamente los controles SHA necesarios en la interfaz.
3. Validar con SQLite temporal y procesos controlados. Probar dos Flask consultando el mismo SHA, reinicio de Flask con el hijo vivo, terminación inesperada, reutilización de PID, pérdida de token antes de escribir, parada y reanudación, promoción con inicio automático, caída entre creación y lanzamiento y entre lanzamiento y registro, peticiones repetidas, conflicto con metadatos, GET sin escrituras y recuperación de resultados confirmados. Cubrir también heartbeat retrasado con proceso vivo, identidad desconocida, manifiesto sustituido y checkpoint forzado sin falsas ausencias.
4. Una vez que el trabajo real de metadatos termine, verificar por consulta de solo lectura que trabajadores y bloqueos estén inactivos. Con autorización, cerrar Flask, hacer una copia consistente de SQLite y validar el arranque y la migración en una copia aislada. Revisar en la copia integridad, generación activa y recuentos de metadatos. Solo entonces aplicar la migración aditiva a la base habitual, arrancar con la nueva versión y comprobar en lectura que se conservaron los datos. Mantener SHA #2 detenido hasta una autorización explícita de reanudación. Si falla la validación, conservar la copia y detener el despliegue sin vaciar ni cambiar las exclusiones.

Tras validar la corrección SHA, se podrá autorizar un checkpoint extraordinario con commit, push y verificación de GitHub. Quedan como trabajos separados el progreso de metadatos cada 3 s, el listado visible cada 10 s y la cobertura cada 60 s, condicionando las dos últimas consultas a cambios confirmados y sin sondeos simultáneos. Se mantiene la propuesta de Inventario con pestañas, centro de control común y exclusiones configurables para SyncFolders, preservando los datos reales y las decisiones manuales.

### Etapa 3E.3.2B · Worker SHA-256 implementado y validado en aislamiento

Implementación entregada en `3E.3.2B-worker-sha.patch`, con 19 archivos. Se trabajó sobre una copia temporal del árbol local porque el Flask habitual estaba ejecutándose con `run.py` y el recargador disponible. El parche no se aplicó al código vigilado. Tampoco se arrancó la aplicación habitual, se consultó su SQLite ni se modificó el trabajo real o el SHA #2. La comprobación de aplicación del parche con `git apply --check --whitespace=error` pasó en el árbol original.

El SHA se ejecuta en un proceso Python separado por intento. Reutiliza el intérprete Windows, el contexto Flask mínimo, la identidad de proceso, los bloqueos y el diario de actividad. SQLite controla token, PID, identidad, generación, bloqueo y frontera confirmada. La reserva de escritura precede a la comprobación de propiedad. No se conserva una transacción de escritura mientras se lee el original. Resultados, invalidaciones y cursor se confirman juntos. El estado se puede consultar desde otro Flask o después de reiniciar el lanzador sin interrumpir al hijo.

La migración `add_sha_worker.py` añade identidad de arranque, fecha de parada, cursor `(folder_id, id)`, marca estable de pasada y clave manual opcional con índice único. Reutiliza token de intento, lease, heartbeat y unicidad de la asociación automática. No altera `multimedia_file` ni los datos históricos. Los trabajos anteriores sin marca se reinician desde el manifiesto activo si se reanudan. El SHA #2 permanece interrumpido y las columnas redundantes se conservan en este despliegue. Si hubo errores, la reanudación repasa el manifiesto para incluir los fallidos, aprovechando los resultados válidos y las verificaciones forzadas ya realizadas por el trabajo.

El supervisor periódico y el observador del proceso concilian intentos abandonados. Un PID vivo conserva el bloqueo aunque se retrase el heartbeat. Una identidad incierta se muestra como tal y conserva el bloqueo. En Windows, fue necesario distinguir un proceso terminado cuyo identificador aún se puede consultar mediante un handle abierto. El ayudante común observa ahora la hora de salida junto con la de creación. El análisis visual mantiene sus propios hilos y queda pendiente.

Los GET de SHA y el historial compartido consultan estado persistido y observado. La interfaz distingue espera por bloqueo, lanzamiento pendiente, identidad incierta, actividad retrasada y parada solicitada. Se añadió `POST /photos/api/inventory/jobs/{id}/stop`. El inicio manual admite `request_key` para repetir la misma acción y la interfaz la conserva hasta confirmar la respuesta. El inicio automático conserva una sola asociación por descubrimiento y deja la intención pendiente si existe un bloqueo.

**Validación aislada:** 11 pruebas focalizadas superadas con SQLite temporal. Incluyeron procesos Windows reales, salida del Flask lanzador con el hijo vivo, dos procesos Flask de consulta, terminación y recuperación, PID reutilizado e incierto, pérdida de token, parada, checkpoint, SHA normal y forzado, despacho repetido, conflicto simulado con metadatos, fallos de lanzamiento, ausencia de falsas ausencias y migración repetida. Pasaron la sintaxis Python y JavaScript y `git diff --check`. Quedan para 3E.3.2C la prueba con una copia consistente de la base habitual, la validación del arranque en el entorno habitual y una comprobación con un manifiesto grande. Una lectura bloqueada por la unidad puede retrasar la parada cooperativa. Los GET y la recuperación conservadora mantienen el bloqueo en ese caso.

**3E.3.2C · Despliegue técnico local realizado el 4 de diciembre de 2026.** Las tres actuaciones se agruparon en un único despliegue. Se comprobó que Flask estaba detenido y que no quedaban trabajos activos ni bloqueos. Se aplicó `3E.3.2B-worker-sha.patch` con las migraciones aditivas. La copia SQLite y la exportación de decisiones (0 registros) están en `%LOCALAPPDATA%\OrganizandoFotos\backups\worker-sha-20261204-090855`. SQLite pasó integridad y claves foráneas. El cotejo con la copia confirmó la conservación de raíces, manifiestos, metadatos, checkpoints, inventario con hashes, trabajos, decisiones y tablas legacy. SHA #2 sigue interrumpido en la generación 1, con 0 archivos procesados.

El análisis visual usa un proceso independiente con el mismo mecanismo de lanzamiento, identificación y recuperación que SHA. Guarda cada resultado con su checkpoint y admite parada cooperativa y reanudación explícita. Un intento interrumpido solo se reanuda por orden del usuario. La intención automática de un descubrimiento válido puede despachar su primer intento.

Metadatos conserva diagnóstico acotado con excepción original, código SQLite si existe, fase, lote en curso, último lote confirmado y archivo cuando puede identificarlo. Los nuevos resultados conservan categorías y ejemplos acotados de avisos de ExifTool. El fallo histórico #1 sigue sin excepción identificable. No se incorporaron reintentos.

Pasaron ocho pruebas focalizadas con SQLite temporal, incluyendo procesos Windows, exclusión de lanzamientos duplicados, parada y recuperación, y reversión del lote de metadatos ante un error SQLite. Flask quedó disponible en `127.0.0.1:5000`. Se verificaron por GET el inventario, SHA, metadatos y descubrimiento, y se recibió el 404 esperado al consultar un trabajo visual inexistente. Tras el arranque se comprobó que no había trabajos nuevos ni bloqueos. Queda la validación manual del propietario con un ámbito pequeño.

**3E.3.6** recoge la propuesta de exclusiones configurables, incluido SyncFolders.

### Incidencia · Fallo del trabajo de metadatos #1

Diagnóstico del 4 de diciembre de 2026 con registros existentes y SQLite en modo de solo lectura. Las horas indicadas corresponden al 3 de diciembre en Europe/Madrid.

- **Causa acreditada.** Metadatos #1 terminó a las 17:50:32 con `metadata_persistence_error`. El extractor emite ese código al capturar una excepción de SQLAlchemy en el bucle de lotes y revertir la transacción. El código elimina el encadenamiento de la excepción y el worker descarta stderr y stdout. Los registros disponibles no permiten identificar si falló la apertura de la transacción, una consulta, el flush o el commit, ni confirmar un bloqueo SQLite concreto. Los 36,5 s desde el último heartbeat no permiten localizar la operación. La terminación `failed` fue persistida por la ruta de fallo controlado. La pérdida de propiedad y la detección de un proceso desaparecido siguen rutas distintas. El descubrimiento #3 arrancó a las 18:41:10, después del fallo. No hay evidencia de interferencia de ese trabajo ni de otro proceso Flask.
- **Progreso confirmado.** Los checkpoints contienen 32.975 filas, con 32.973 procesadas, 2 errores y 3.375 advertencias. El contador registró el lote 1.320 como preparado. Con lotes de 25, los resultados confirmados equivalen a 1.319 lotes completos. El fallo revirtió el lote en curso. El último resultado verificable en la muestra de cierre es `IMG_0365.JPG`, en `fotos 2008/09-septiembre/02-pirineo aragones`, a las 17:49:52. El trabajo dejó nulos `current_folder` y `last_path`. Los registros no identifican el archivo en curso durante el fallo.
- **Errores y advertencias de ExifTool.** `VID-20130910-WA0002.mp4` e `IMG_7710.CR2` tienen el código `file_extraction_error`, que corresponde a una respuesta de ExifTool con etiqueta `Error`. Ambos siguen en el manifiesto activo y sus registros de metadatos siguen en estado de error. Estos fallos de archivo se confirmaron en checkpoints y son distintos del fallo de persistencia del trabajo. Se conserva el recuento de avisos, pero el payload descarta el texto de `Warning` y `Error`. Sin ese texto no se pueden ordenar las causas ni separar avisos informativos, pérdida parcial de metadatos y archivos parcialmente legibles.
- **Generación activa y recuperación.** Descubrimiento #3 completó la raíz Familiares con subcarpetas, 2.272 carpetas y 162.962 archivos, sin errores. Promovió la generación 2 a las 19:04:27, hora del último heartbeat, y dejó vacío el campo de candidata. El registro final identifica al PID 140284 y SQLite ya no asigna propietario. El modo SHA posterior es manual. No se encontraron trabajos activos ni bloqueos. SHA #2 sigue interrumpido, con cero hashes. El trabajo de metadatos #1 pertenece a la generación 1, por lo que su reanudación directa se rechaza. Los resultados embebidos se guardan por ruta y origen. La promoción conserva los compatibles y marca como desactualizados los que se detectan cambiados o ausentes. Consultas acotadas verificaron compatibilidad de la muestra con la generación 2. No se completó el recuento de compatibilidad de todos los archivos. Con autorización, un trabajo normal sobre la generación 2 podrá reutilizar resultados que mantengan tamaño, mtime, perfil, versión de ExifTool y compatibilidad SHA cuando proceda. Los dos registros erróneos no son reutilizables y volverían a intentarse.
- **Corrección recomendada.** Guardar un diagnóstico técnico acotado y saneado con fase, trabajo, lote, clase y código SQLite, conservando el error original en un registro interno. Registrar por separado último lote confirmado y lote en curso, y conservar categorías de advertencia con ejemplos limitados. Probar contención, fallo de persistencia y conservación de checkpoints con SQLite temporal antes de decidir una política de reintentos.
- **Seguimiento.** La corrección del diagnóstico se incorporó con el despliegue local de los workers. Queda la validación desde la aplicación por el propietario.

### Inventario multimedia · Selector y cobertura de la carpeta

La lista del selector volvía a auditar los manifiestos activos y superaba el límite HTTP de 12 s. Selección, actualización automática y consultas pesadas competían entre sí. El selector usa los índices del manifiesto promovido. La cobertura consulta SQLite y enlaza únicamente las rutas con resultados guardados. Las peticiones de una selección anterior se descartan y los fallos reales se muestran como «No disponible».

El resumen distingue los archivos del manifiesto, el ámbito aplicable a SHA y metadatos y las imágenes con SHA vigente o resultados visuales previos. Muestra cobertura y advertencias, y separa los trabajos activos, candidatos e históricos por generación. Los trabajos de una generación anterior quedan fuera de la reanudación. Los análisis normales siguen usando los endpoints existentes.

Validado en Edge con Carreras, Familiares y cambios rápidos entre ambas, sin ejecutar trabajos. La cobertura se mostró en unos 4 s y 14 s respectivamente en esa pasada. El tiempo puede variar con la lectura de la base habitual. Pasaron dos pruebas focalizadas del Explorador con SQLite temporal, incluyendo la cobertura sin acceso a los originales.

### SQLite · Contención al reanudar SHA

El 4 de diciembre de 2026 a las 09:59, `POST /photos/api/inventory/jobs/1/resume` devolvió 500. El traceback sitúa el fallo en el `COMMIT` de `resume_index_job`, cuando Flask intentaba poner SHA #1 en cola y guardar su bloqueo. El registro no identifica al proceso que impedía el commit. El trabajo seguía interrumpido, con 1.857 archivos procesados y sin propietario.

Flask y los workers configuran por conexión `busy_timeout=30000`, `synchronous=FULL` y `foreign_keys=ON`. Flask comprueba el modo persistente al arrancar y habilita WAL en discos fijos NTFS/ReFS verificados fuera de ubicaciones sincronizadas. La base habitual permanece en `F:\OneDrive\Phyton\organizando-fotos\data\multimedia.db`, en modo DELETE. Si se autoriza el traslado, `ORGANIZANDOFOTOS_DB_PATH` permite apuntar a una base existente en `%LOCALAPPDATA%\OrganizandoFotos\data\multimedia.db`. Los workers heredan la ruta efectiva y rechazan destinos inexistentes o vacíos.

Se revierte la transacción nativa cuando SQLite rechaza el commit por contención y se devuelve HTTP 503 en las operaciones afectadas. En una prueba con DELETE se reprodujo el bloqueo y se verificó que el cambio fallido no quedaba pendiente para un commit posterior. En WAL temporal, un worker en otro proceso confirmó mientras un lector mantenía su snapshot. El inventario lee la cobertura por lotes y cierra las lecturas entre ellos. Los checkpoints siguen confirmándose de forma atómica y los lanzadores de SHA, visual y metadatos sueltan la transacción antes de crear el subprocesso. La auditoría completa de SHA se ejecuta en el worker antes de procesar archivos. Se desactivó el recargador en `run.py`.

Flask quedó disponible con los cuatro valores efectivos confirmados también desde la conexión de worker. La cobertura real respondió en 10,9 s para Carreras y 47,5 s para Familiares en esa pasada. La base coincide con una raíz de OneDrive registrada. SHA #1 conserva su checkpoint y sigue interrumpido.

### Inventario multimedia · Rediseño integral

Un selector persistente reúne bibliotecas y ámbitos. **Resumen** muestra cobertura persistida y fecha de lectura. **Trabajos** reúne descubrimiento, SHA, metadatos y visual con controles de parada y reanudación, generaciones, historial y detalles bajo demanda. **Configuración** reúne registro, subcarpetas, opciones de inicio SHA y operaciones avanzadas. La recuperación sigue siendo «Preguntar al iniciar».

La cobertura EXIF procede del mismo cálculo para el resumen y las consultas de metadatos. Se actualiza tras el avance confirmado o al finalizar un trabajo, con actualización manual y conservación de la última lectura marcada como desactualizada si falla. En Carreras se verificaron 53.459 resultados vigentes, 1 sin metadatos, 41.863 pendientes y 15 errores. El total de imágenes del manifiesto se calcula aparte de las que tienen SHA vigente para análisis visual.

Archivos y metadatos individuales se consultan en el Explorador. La similitud visual se trasladó a Revisar duplicados. El vaciado está en Mantenimiento, exige confirmación y se bloquea ante trabajos, bloqueos pendientes o decisiones de revisión registradas. Validación básica en Edge y en SQLite temporal, sin iniciar trabajos ni vaciar datos reales.

El selector principal del Inventario enumera exclusivamente raíces registradas. El ámbito completo es el predeterminado al cambiar de biblioteca. Las subcarpetas se eligen con el árbol paginado del Explorador y el ámbito, incluida la opción de descendientes, se conserva al recargar. La cobertura consulta el manifiesto activo y el historial distingue los trabajos del ámbito seleccionado, superior e inferior. La vista de una carpeta sin sus descendientes no amplía ni reanuda trabajos de ámbito superior. Cuando los workers existentes no permiten iniciar un análisis directo sin ampliar el ámbito, la interfaz indica que deben incluirse los descendientes.

### Etapa 3E.3.5 · Recuperación de trabajos al arrancar (planificada)

El propietario ha aprobado **«Preguntar al iniciar»** como política predeterminada para descubrimiento, SHA-256, metadatos, análisis visual y futuras miniaturas. La reanudación de un trabajo interrumpido requiere autorización expresa del usuario para ese trabajo. El inicio automático de SHA-256 tras un descubrimiento válido sigue siendo una opción independiente.

- **3E.3.5.1 — Detección de trabajos interrumpidos al arrancar.** Distinguir las interrupciones de las paradas voluntarias y de los workers que siguen activos. Verificar identidad, disponibilidad del ámbito, generación y bloqueos para determinar qué trabajos son reanudables. Si la identidad es incierta, conservar el bloqueo y evitar un segundo worker. Preservar los resultados y checkpoints confirmados.
- **3E.3.5.2 — Ventana de recuperación y selección de trabajos.** Mostrar los trabajos interrumpidos, permitir seleccionarlos individualmente y pedir confirmación antes de reanudar los elegidos. Ofrecer «Continuar sin reanudar ninguno». Mantener detenidos los trabajos parados voluntariamente y dejar los trabajos no recuperados accesibles desde el centro de control.
- **3E.3.5.3 — Validación de recuperación tras cierre, reinicio y apagado.** Verificar que se respeta la selección, que los workers aún activos no se duplican y que los trabajos reanudados continúan desde el progreso confirmado. Cubrir identidad incierta, ámbito no disponible, generación incompatible y bloqueos. Confirmar que los originales permanecen intactos.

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
