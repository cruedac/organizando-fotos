# Database Schema Definitions

Esta carpeta contiene las definiciones SQL puras de todas las tablas de la base de datos.

## Propósito

Consolidar todas las definiciones de tablas en un solo lugar para:
- Facilitar la recreación completa de la base de datos desde cero
- Documentar la estructura completa del esquema
- Permitir migraciones y respaldos consistentes
- Habilitar la funcionalidad de "reset database" en el menú de mantenimiento

## Estructura de Archivos

Los archivos contienen las definiciones SQL puras de cada tabla:

- `file_types.py` - Catálogo de tipos de archivo (extensiones permitidas)
- `movies.py` - Catálogo de videos/películas con todos sus metadatos
- `support_types.py` - Catálogo de tipos de soporte físico/digital
- `photo_scans.py` - Tablas de escaneo de fotos (photos_scan y photos_scan_summary)
- `dynamic_tables.py` - Sistema de tablas dinámicas creadas por el usuario

El inventario persistente de archivos multimedia (`multimedia_file` y
`multimedia_index_job`) se crea mediante la migración aditiva
`migrations/add_multimedia_inventory.py`. No depende de `photos_scan`: el
inventario identifica archivos por su ruta normalizada y los trabajos guardan
su propio estado reanudable.

## Descubrimiento de carpetas multimedia

Las carpetas se eligen desde el explorador integrado y se registran en
`multimedia_root`; ya no es necesario incluir cada ruta en
`MULTIMEDIA_ALLOWED_ROOTS`. En Windows se enumeran las letras de unidad
disponibles para la cuenta que ejecuta Flask, incluidas las unidades de red
mapeadas. La navegación del filesystem ocurre en un proceso temporal con
timeout para que una unidad de red desconectada no bloquee Flask. La raíz
seleccionada se valida antes de registrarla y las rutas duplicadas se
normalizan para evitar registros repetidos.

La migración aditiva `migrations/add_multimedia_folders.py` crea
`multimedia_root`, `multimedia_folder` y `multimedia_discovery_job`. No rellena
carpetas durante la migración ni altera tablas de inventario o del scanner
antiguo. Cada carpeta guarda conteos directos de archivos normales, archivos
con extensiones multimedia registradas y subcarpetas. Enlaces simbólicos y
junctions se omiten. El descubrimiento solo enumera entradas del directorio:
no lee el contenido de los archivos, no calcula hashes, no extrae metadatos ni
crea miniaturas.

Las API están bajo `/photos/api/inventory/discovery`: `GET/POST /roots`
consulta y registra carpetas; `GET /folder-browser/drives` lista unidades;
`GET /folder-browser/directories?path=...` navega subcarpetas y
`POST /folder-browser/select` valida la selección. `POST /jobs` crea un
trabajo por carpeta;
`GET /jobs/<id>` consulta el progreso; y `POST /jobs/<id>/resume` reanuda
trabajos interrumpidos o vuelve a intentar carpetas con errores. Los trabajos
usan el bloqueo multimedia compartido y commits por carpeta/lotes. Una raíz no
disponible o una carpeta inaccesible se conserva con su estado y error; nunca
se interpreta como una carpeta vacía. Esta etapa no elimina ni marca carpetas
o archivos previos como desaparecidos, incluso cuando el descubrimiento es
parcial.

Durante la enumeración, el worker acumula las subcarpetas encontradas en
memoria y las persiste al terminar esa carpeta; los heartbeats del lease se
confirman por separado. Así evita mantener una transacción de escritura SQLite
abierta mientras espera al filesystem. Las conexiones SQLite usan un timeout
de 30 segundos para tolerar contención breve entre Flask y el worker.

La opción `Incluir todas las subcarpetas` se guarda tanto en la raíz como en
cada trabajo. Si está desactivada, solo se enumeran los archivos y directorios
directamente dentro de la carpeta; no se crean ni recorren registros hijos. Al
reanudar, se usa siempre el valor guardado en el trabajo. Cambiar la opción de
una carpeta registrada no está permitido mientras tenga un descubrimiento
activo. La migración aditiva
`migrations/add_multimedia_discovery_subfolders.py` añade estas columnas con
valor predeterminado `true` para conservar el comportamiento de los trabajos
existentes; no se ejecuta ningún recorrido durante la migración.

`migrations/add_multimedia_active_generations.py` añade a `multimedia_root`
punteros separados para la generación activa y la candidata, y versiona las
filas de `multimedia_folder` por raíz, generación y ruta. Un descubrimiento
nuevo escribe filas candidatas independientes. El puntero activo solo cambia
en el mismo commit que marca como completo un manifiesto consistente versión 1.
Los candidatos fallidos, detenidos o interrumpidos se conservan para reanudar.
Antes de un descubrimiento posterior, la depuración por lotes conserva la
generación activa, la anterior completa y las generaciones usadas por trabajos
activos o reanudables.

La Fase 2 solo ofrece carpetas que pertenecen a la generación activa de un
descubrimiento con estado `completed`, todas sus carpetas confirmadas y sin
errores. La selección se envía mediante el identificador de raíz y la ruta
relativa de una carpeta descubierta; el backend comprueba de nuevo el árbol y
rechaza rutas físicas arbitrarias. `MultimediaIndexJob` y
`MultimediaVisualJob` guardan la raíz, generación y carpeta de descubrimiento
asociadas. Para SHA-256, el worker recorre únicamente las carpetas confirmadas
dentro del ámbito seleccionado; las rutas nuevas que aparezcan después del
descubrimiento no se incorporan. La opción no recursiva limita el análisis a
los archivos directos de la carpeta seleccionada. La migración aditiva
`migrations/add_analysis_discovery_source.py` agrega estos campos nullable,
preservando los trabajos ya existentes.

La migración puede revertirse con `downgrade()` porque solo elimina estas tres
tablas nuevas. Esa operación también elimina todos los datos de raíces,
carpetas y trabajos de descubrimiento; no debe ejecutarse si se quieren
conservar esos resultados.

### Recuperación y limpieza del inventario de carpetas

`migrations/add_multimedia_discovery_controls.py` agrega a
`multimedia_discovery_job` los campos de cancelación, identidad del proceso
trabajador y última carpeta confirmada. La migración es aditiva e idempotente.
Su `downgrade()` falla explícitamente: SQLite no permite eliminar columnas de
forma segura en todas las versiones admitidas, por lo que la reversión requiere
un procedimiento de migración de esquema específico.

El descubrimiento se ejecuta en un proceso Python hijo, separado de Flask. La
parada solicita cancelación, espera un tiempo limitado y solo termina el hijo
si coincide su PID e identidad de creación persistida. Si el proceso no puede
identificarse o confirmarse como terminado, la operación falla de forma
explícita y no se libera el bloqueo. Los trabajos detenidos o interrumpidos se
pueden reanudar en `POST /photos/api/inventory/discovery/jobs/<id>/resume`;
`POST /photos/api/inventory/discovery/jobs/<id>/stop` solicita la parada.
El progreso confirmado por carpeta y los identificadores existentes se
conservan al reanudar.

El descubrimiento omite, sin distinguir mayúsculas, los directorios
`$RECYCLE.BIN`, `RECYCLER`, `System Volume Information`, `Recovery`,
`$WinREAgent` y `Config.Msi`, y los archivos `pagefile.sys`, `swapfile.sys`,
`hiberfil.sys` y `DumpStack.log` con variantes sufijadas. No se excluyen todas
las carpetas ocultas o de sistema; por ejemplo, los directorios ocultos
personales siguen siendo elegibles.

El botón de vaciado exige escribir `REINICIAR INVENTARIO` y llama a
`POST /photos/api/inventory/reset`. En una transacción se vacían únicamente
`multimedia_duplicate_review`, `multimedia_visual_job`,
`multimedia_index_job`, `multimedia_discovery_job`,
`multimedia_operation_lock`, `multimedia_folder`, `multimedia_root` y
`multimedia_file`; se conserva el esquema, `photos_scan`,
`photos_scan_summary`, los informes de importación y todos los originales.
Antes de limpiar se detienen los descubrimientos activos y se rechaza la
operación si queda cualquier trabajo o bloqueo multimedia activo. Los
trabajadores legacy de indexación y análisis visual no tienen parada forzada
segura; no se recuperan ni se marcan como detenidos automáticamente durante el
vaciado. Si su estado sigue activo, primero deben finalizarse o recuperarse por
su mecanismo normal y luego puede repetirse la solicitud.

La revisión de duplicados exactos guarda las decisiones por archivo en
`multimedia_duplicate_review`, vinculadas al SHA-256 revisado. La migración
aditiva `migrations/add_duplicate_review.py` crea esta tabla sin modificar las
tablas del scanner antiguo. Las miniaturas se generan bajo demanda en
`data/thumbnails/`, nunca junto a los originales.

Al iniciar la aplicación, los trabajos cuyo lease venció se marcan como
interrumpidos, pero no se reanudan automáticamente. Se pueden reanudar desde
`POST /photos/api/inventory/jobs/<id>/resume`. Para recalcular todos los hashes
de un nuevo trabajo, envía `force_rehash: true` junto a `folder_path` en
`POST /photos/api/inventory/jobs`; por defecto se reutilizan hashes cuando
coinciden el tamaño y `mtime_ns` del archivo.

## Análisis visual

El análisis visual es opcional e independiente del inventario SHA-256. Los
trabajos persistentes se almacenan en `multimedia_visual_job`; los resultados
por archivo (`visual_phash`, `visual_dhash`, versión y estado) se guardan en
`multimedia_file`. `multimedia_operation_lock` coordina trabajos visuales y de
inventario para evitar operaciones simultáneas sobre una misma raíz. La
migración de inventario añade estas tablas/columnas de forma aditiva y no
modifica las tablas de escaneo existentes.

El algoritmo versión 1 calcula un pHash de 64 bits mediante DCT y un dHash de
64 bits. Los grupos comparan ambas distancias de Hamming y requieren que cada
par de fingerprints del grupo cumpla el umbral, evitando unir grupos solo por
similitud transitiva. Los niveles y distancias están en
`VISUAL_SIMILARITY_THRESHOLDS` y se consultan en
`GET /photos/api/inventory/visual/thresholds`.

Los trabajos se crean en
`POST /photos/api/inventory/visual/jobs` con `folder_path`, y opcionalmente
`file_ids` y `force_reanalysis`. El progreso se consulta en
`GET /photos/api/inventory/visual/jobs/<id>` y los trabajos interrumpidos se
reanundan mediante `POST /photos/api/inventory/visual/jobs/<id>/resume`.
Los grupos se consultan en `GET /photos/api/inventory/visual/groups`; los
hashes y el estado de un archivo se consultan en
`GET /photos/api/inventory/visual/files/<id>`.

Desde el mantenimiento de cualquiera de las tablas multimedia se puede reiniciar
el conjunto de datos del inventario. La acción elimina los registros de
`multimedia_duplicate_review`, `multimedia_file`, `multimedia_visual_job`,
`multimedia_index_job` y `multimedia_operation_lock`, pero conserva las tablas,
el esquema y los archivos originales. Requiere escribir `REINICIAR INVENTARIO`
y se bloquea mientras haya trabajos activos. No elimina los registros de
`photos_scan` ni `photos_scan_summary`.

Se procesan imágenes decodificables por Pillow y archivos RAW compatibles con
rawpy, dentro de una lista de formatos permitidos y del límite
`VISUAL_MAX_IMAGE_PIXELS`. El análisis lee los originales sin escribir en
ellos, rechaza enlaces simbólicos/junctions y no devuelve rutas absolutas en
las respuestas de la API. El parámetro `force_reanalysis: true` evita la
reutilización de resultados visuales previos.

La gestión web está disponible en `/photos/inventory`. El explorador integrado
enumera las unidades accesibles para la cuenta del servidor y no requiere
`MULTIMEDIA_ALLOWED_ROOTS`; las rutas pertenecen al servidor donde corre Flask,
no al ordenador cliente del navegador. La navegación no sigue enlaces
simbólicos ni junctions. Cada petición de filesystem se ejecuta en un proceso
temporal con límite de tiempo para que una unidad de red no responda de forma
indefinida.

Esta pantalla usa las tablas del inventario y los endpoints de trabajo ya
existentes. El scanner antiguo sigue disponible y conserva sus tablas
`photos_scan` y `photos_scan_summary`; ambos flujos no comparten datos de
escaneo. La página muestra progreso consultado del backend, archivos, errores,
duplicados SHA-256 e, cuando está habilitado, grupos visuales y sus distancias
máximas pHash/dHash.

La pantalla `/photos/inventory/duplicates` compara globalmente archivos con
SHA-256 válido, permite guardar una copia elegida para conservar y candidatas
de revisión. Esas decisiones no ejecutan acciones sobre los originales. Los
duplicados exactos se consideran equivalentes y no reciben una recomendación
automática; la futura recomendación visual se basa primero en procedencia
fiable, después en resolución, tamaño y, ante empate, no elige.

La lista usa `GET /photos/api/inventory/duplicate-review` con filtros de
copias mínimas/máximas (`min_copies`, `max_copies`), bytes recuperables
(`min_size`, `max_size`), ubicación y estado, más orden y paginación de grupos.
Los detalles de cada grupo se cargan por páginas desde
`GET /photos/api/inventory/duplicate-review/<sha256>`; `PUT` sobre esa ruta
guarda la decisión de un archivo. Las miniaturas se sirven por el endpoint
controlado `GET /photos/api/inventory/duplicate-review/<file_id>/thumbnail`.

**Orden de creación**: El script `database/init_database.py` las ejecuta en el orden correcto
considerando las dependencias de claves foráneas.

## Uso

Cada archivo exporta dos funciones:

- `create_table(connection)` - Crea la tabla con todos sus campos, índices y constraints
- `seed_data(connection)` - Opcionalmente pobla datos iniciales (ej: FileType.init_db())

El script `database/init_database.py` ejecuta todos estos esquemas en orden.

### Monitorización y actividad de workers

La migración aditiva `migrations/add_multimedia_worker_monitoring.py` añade
fase, elemento actual, PID cuando aplica, heartbeat y checkpoint a los trabajos
de descubrimiento, SHA-256 y análisis visual. `heartbeat_at` refleja actividad
del worker; `checkpoint_at` solo cambia cuando se confirma progreso. Un worker
vivo sin checkpoint reciente se muestra primero como sin progreso y pasa a
`STALLED` tras 15 minutos. Si el registro del worker desaparece, el trabajo se
presenta como `WORKER LOST`; su progreso confirmado se conserva y no se inicia
otro worker automáticamente.

La actividad reciente se escribe además en
`logs/multimedia-workers/<tipo>-<id>.jsonl`, independiente de SQLite, con
retención acotada. El endpoint
`/photos/api/inventory/worker-activity/<tipo>/<id>` permite leer esos eventos
aunque la consulta SQLite de progreso esté fallando. El navegador conserva el
último panel recibido, muestra `CONNECTION LOST` o el error HTTP de Flask por
separado y reintenta el polling sin iniciar trabajos.

## Notas Importantes

1. **SQLite**: Los esquemas están optimizados para SQLite (tipos de datos, sintaxis de índices)
2. **Datos de referencia**: Algunas tablas (file_types, tipo_soporte) deben poblarse con datos iniciales
3. **Tablas dinámicas**: Las tablas creadas por usuarios desde la UI no están aquí, se descubren automáticamente
4. **Legacy**: La tabla `movies` mantiene nombres de columna en MAYÚSCULAS por compatibilidad con SQL legacy

## Sincronización con Modelos ORM

Los modelos SQLAlchemy en `app/models/` deben mantenerse sincronizados con estos esquemas SQL.

**Cuando cambies un esquema aquí, actualiza también el modelo ORM correspondiente.**
