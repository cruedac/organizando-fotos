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

Se procesan imágenes decodificables por Pillow y archivos RAW compatibles con
rawpy, dentro de una lista de formatos permitidos y del límite
`VISUAL_MAX_IMAGE_PIXELS`. El análisis lee los originales sin escribir en
ellos, rechaza enlaces simbólicos/junctions y no devuelve rutas absolutas en
las respuestas de la API. El parámetro `force_reanalysis: true` evita la
reutilización de resultados visuales previos.

La gestión web está disponible en `/photos/inventory`. Las carpetas que se
pueden explorar deben definirse en la configuración del servidor mediante
`MULTIMEDIA_ALLOWED_ROOTS` (lista de rutas o variable de entorno separada por
el separador de rutas del sistema). El explorador solo navega dentro de estas
raíces y no sigue enlaces simbólicos ni junctions. En un despliegue remoto,
las rutas pertenecen al servidor donde corre Flask; el navegador del usuario
no puede seleccionar una carpeta del ordenador cliente.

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

## Notas Importantes

1. **SQLite**: Los esquemas están optimizados para SQLite (tipos de datos, sintaxis de índices)
2. **Datos de referencia**: Algunas tablas (file_types, tipo_soporte) deben poblarse con datos iniciales
3. **Tablas dinámicas**: Las tablas creadas por usuarios desde la UI no están aquí, se descubren automáticamente
4. **Legacy**: La tabla `movies` mantiene nombres de columna en MAYÚSCULAS por compatibilidad con SQL legacy

## Sincronización con Modelos ORM

Los modelos SQLAlchemy en `app/models/` deben mantenerse sincronizados con estos esquemas SQL.

**Cuando cambies un esquema aquí, actualiza también el modelo ORM correspondiente.**
