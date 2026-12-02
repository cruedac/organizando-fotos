# Estado actual del proyecto - organizando-fotos

> **Actualizado:** 2 de diciembre de 2026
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
