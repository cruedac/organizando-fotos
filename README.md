# Organizando Fotos · 1.0.0

[Notas de la primera versión estable](CHANGELOG.md) · [Guía de uso](GUIA_USUARIO.md) · [Estado técnico](ESTADO_PROYECTO.md)

Aplicación web en Flask para descubrir, indexar y consultar archivos multimedia. Usa SQLite mediante SQLAlchemy y una interfaz responsive basada en Jinja2, Bootstrap 5 y JavaScript.

Pensada para uso local en Windows. Los análisis leen los originales. **Organizar fotografías** puede mover archivos y **Duplicados exactos** permite borrar copias definitivamente tras una confirmación explícita. Conserva una copia independiente de tus fotografías.

## Navegación de la versión 1.0.0

- **Inventario multimedia** abre el panel de trabajos desde Inicio o la barra principal.
- **Fotos** reúne el explorador, el análisis de carpetas, los resúmenes y la revisión de duplicados.
- **Racing** permite catalogar, revisar propuestas, consultar documentación y estadísticas por temporada y organizar fotos. El Dot admite lotes, pausas, omisiones, auditoría de cobertura y reanálisis de categorías mezcladas. El reconocimiento local puede consultar clasificaciones públicas. Revisa las propuestas antes de confirmarlas.
- **Utilidades** incluye Calidad fotográfica, con análisis general y de competición.
- **Mantenimiento** crea una copia manual SQLite con progreso y conserva el destino anterior hasta publicar el nuevo archivo.

**Antes de actualizar el código**, copia los datos de `data/` e `imports/` fuera del repositorio. Las versiones antiguas incluían archivos que Git puede retirar al actualizar. Para preparar la copia, detén los trabajos y cierra la aplicación. Guarda una copia de la base principal, del estado del Dot y de los modelos locales antes de instalar las dependencias y arrancar la nueva versión. Consulta [las notas de actualización](CHANGELOG.md).

## Funcionalidades

### Inventario multimedia

- Registro de raíces y carpetas desde el navegador de unidades o por ruta.
- Descubrimiento recursivo con generaciones activa y candidata.
- Actualización incremental y verificación forzada del inventario.
- Indexación SHA-256 en trabajos reanudables y supervisados.
- Extracción separada de metadatos con ExifTool.
- Consulta de metadatos, cobertura, GPS, dimensiones y datos técnicos sin leer los originales desde las vistas.
- Análisis visual con firmas perceptuales y grupos de similitud.
- Exploración paginada de carpetas y archivos.
- Detección de duplicados exactos por SHA-256 y revisión manual de decisiones.
- Exportación de decisiones de duplicados para restauración posterior.
- Detención cooperativa y recuperación controlada de trabajos interrumpidos.

### Análisis por carpetas

- Escaneo recursivo configurable con/sin subdirectorios.
- Conteo por imágenes, vídeos y audio.
- Distribución por extensión y detección de archivos sin extensión.
- Progreso en tiempo real mediante Server-Sent Events.
- Resúmenes agregados y detalle persistente por carpeta.
- Conservación separada de escaneos históricos y del inventario persistente.

### Catálogo de vídeos

- CRUD de películas y metadatos técnicos.
- Búsqueda por título, descripción, categoría, año y tipo de medio.
- Gestión de soportes físicos y digitales.
- Importación desde CSV y SQL.
- Paginación y filtros sincronizados con la base de datos.

### Administración

- Tablas dinámicas con tipos TEXT, INTEGER, REAL, DATE, DATETIME y BOOLEAN.
- CRUD de campos y registros con salvaguardas.
- Gestión de tipos de archivo y tipos de soporte.
- Estadísticas en vivo de SQLite.
- Copias de seguridad y exportación/importación de tablas y base de datos.
- Vaciamiento protegido del inventario tras confirmación.

## Diagrama de funcionalidades

```mermaid
flowchart TD
    U[Usuario en navegador] --> UI[Interfaz Flask + Jinja + JavaScript]

    UI --> ANALISIS[Análisis por carpetas]
    UI --> INVENTARIO[Inventario multimedia]
    UI --> VIDEOS[Catálogo de vídeos]
    UI --> ADMIN[Administración]

    subgraph Fotos["Fotos y multimedia"]
        ANALISIS --> ESCANEO[Descubrimiento rápido]
        ESCANEO --> SSE[Progreso SSE]
        ESCANEO --> RESUMEN[Resúmenes y detalle por carpeta]

        INVENTARIO --> RAICES[Registrar raíces]
        RAICES --> DESCUBRIR[Crear generación candidata]
        DESCUBRIR --> PROMOVER[Promover manifiesto completo]
        PROMOVER --> SHA[Indexación SHA-256]
        PROMOVER --> META[Extracción ExifTool]
        SHA --> DUP[Duplicados exactos]
        SHA --> VISUAL[Análisis visual]
        META --> CONSULTA[Metadatos, GPS y cobertura]

        DESCUBRIR --> TRABAJOS[Trabajos reanudables]
        SHA --> TRABAJOS
        META --> TRABAJOS
        VISUAL --> TRABAJOS
        TRABAJOS --> EXPLORADOR[Explorador paginado]
        TRABAJOS --> REVIEW[Revisión de duplicados]
    end

    VIDEOS --> PELIS[CRUD y búsqueda]
    ADMIN --> TABLAS[Tablas dinámicas]
    ADMIN --> TIPOS[Tipos de archivo y soporte]
    ADMIN --> MANT[Backup, importación y estadísticas]

    subgraph Persistencia["Persistencia local"]
        DB[(SQLite multimedia.db)]
        LOGS[Logs rotativos]
        REPORTES[Informes de importación]
        THUMB[Miniaturas y cachés]
    end

    RESUMEN --> DB
    PROMOVER --> DB
    SHA --> DB
    META --> DB
    DUP --> DB
    VISUAL --> DB
    PELIS --> DB
    TABLAS --> DB
    TIPOS --> DB
    MANT --> DB
    MANT --> LOGS
    MANT --> REPORTES
    REVIEW --> THUMB

    ORIGINALES[(Archivos originales)]
    ESCANEO -. solo descubre .-> ORIGINALES
    SHA -. lectura SHA sin modificar .-> ORIGINALES
    META -. lectura ExifTool sin modificar .-> ORIGINALES
    VISUAL -. lectura visual sin modificar .-> ORIGINALES
```

## Requisitos

- Windows recomendado.
- Python 3.12 recomendado para reproducir el entorno de validación.
- SQLite 3.35 o posterior para operaciones de migración compatibles.
- ExifTool opcional para extracción avanzada de metadatos.

La ruta predeterminada de ExifTool es `C:\Herramientas\ExifTool\exiftool.exe`. Puede modificarse con la variable `MULTIMEDIA_EXIFTOOL` en `.env`.

## Instalación

1. Clonar el repositorio:

```powershell
git clone https://github.com/cruedac/organizando-fotos.git
Set-Location organizando-fotos
```

2. Crear y activar el entorno virtual:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

3. Instalar dependencias:

```powershell
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

4. Crear la configuración local:

```powershell
Copy-Item .env.example .env
```

Edita `.env` solo si necesitas rutas o opciones específicas. No añadas credenciales reales al repositorio.

Variables principales:

| Variable | Uso |
|---|---|
| `SECRET_KEY` | Clave de sesión Flask. |
| `ORGANIZANDOFOTOS_DB_PATH` | Ruta opcional a otra base SQLite. |
| `MULTIMEDIA_ALLOWED_ROOTS` | Raíces permitidas separadas por `;` en Windows. Vacía permite usar la lista usual de administración. |
| `MULTIMEDIA_EXIFTOOL` | Ruta al ejecutable ExifTool. |

## Inicio

Desde el directorio del proyecto:

```powershell
.\.venv\Scripts\python.exe run.py
```

Abrir `http://127.0.0.1:5000`.

El arranque crea o actualiza la estructura SQLite, aplica las migraciones aditivas y prepara `uploads/`, `logs/` y `data/import_reports/`.

## Uso básico

### Analizar carpetas

1. Abrir **Fotos → Analizar contenido**.
2. Seleccionar una carpeta.
3. Elegir si se incluyen subdirectorios.
4. Ejecutar el escaneo y guardar el resumen si se desea conservarlo.

### Gestionar el inventario persistente

1. Abrir **Inventario multimedia**.
2. Registrar una raíz o elegir una ya registrada.
3. Ejecutar el descubrimiento y revisar el ámbito.
4. Iniciar SHA-256, extracción de metadatos o análisis visual según necesidad.
5. Consultar el progreso y reanudar solo los trabajos detenidos o interrumpidos que el usuario quiera recuperar.

### Explorar y revisar duplicados

- **Fotos → Explorador multimedia** permite navegar el manifiesto persistente, consultar carpetas, pasar páginas y ver el detalle de archivos.
- **Fotos → Duplicados multimedia** agrupa copias por SHA-256 y permite marcar decisiones sin modificar los originales.

### Vídeos y administración

- **Videos** ofrece catálogo, CRUD, búsqueda y filtros.
- **Mantenimiento** muestra estadísticas, backups, exportaciones e importaciones.
- **Tablas** permite crear tablas dinámicas y gestionar sus registros.
- **Utilidades** contiene herramientas auxiliares de análisis.

## Arquitectura

```text
app/
├── routes/      Blueprints y endpoints Flask
├── models/      Modelos SQLAlchemy y esquema SQLite
├── services/    Descubrimiento, SHA-256, metadatos, visual y trabajos
├── templates/   Vistas Jinja
└── static/      CSS y JavaScript

migrations/      Migraciones aditivas de SQLite
database/        Utilidades de diagnóstico y migración
deploy/          Docker, Nginx y supervisor
tests/           Pruebas focalizadas
data/            Base SQLite y artefactos persistentes
```

Blueprints principales:

| Blueprint | Responsabilidad |
|---|---|
| `main` | Inicio, utilidades y análisis general. |
| `photos` | Escaneos, inventario, metadatos, explorador, calidad y duplicados. |
| `racing` | Catálogo de competición, resultados, entrenamiento, auditoría y organización. |
| `multimedia_explorer` | Consulta JSON de carpetas y archivos. |
| `videos` | Catálogo legacy y gestión de películas. |
| `maintenance` | Estadísticas, backups, tablas e importaciones. |
| `tables` | Tablas y registros dinámicos. |
| `api` | Operaciones JSON complementarias. |

La base predeterminada es `data/multimedia.db`. Los workers comparten SQLite y conservan el progreso mediante checkpoints y bloqueos de operación.

## Persistencia multimedia

El flujo persistente separa cuatro fases:

1. **Descubrimiento:** enumera carpetas y crea un manifiesto candidato.
2. **Promoción:** solo acepta generaciones completas y consistentes.
3. **SHA-256:** reutiliza huellas válidas y verifica cambios antes de invalidar resultados.
4. **Metadatos y análisis visual:** trabajan de forma independiente sobre el manifiesto activo.

Los trabajos tienen recuperación controlada. Al arrancar, la aplicación usa la política predeterminada «Preguntar al iniciar» y no reanuda automáticamente un trabajo interrumpido sin una selección expresa.

## Tipos admitidos

La configuración predeterminada reconoce:

- Imágenes: JPG, JPEG, PNG, GIF, BMP, TIFF, WEBP, HEIC/HEIF, AVIF, SVG y formatos RAW.
- Vídeos: MP4, AVI, MOV, WMV, FLV y MKV.
- Audio: MP3, WAV, OGG, AAC y FLAC.

Los tipos pueden ampliarse desde la gestión de mantenimiento o mediante `Config.ALLOWED_EXTENSIONS`.

## Pruebas

Ejecutar las pruebas disponibles:

```powershell
.\.venv\Scripts\python.exe -m pytest tests
```

Las pruebas de persistencia y concurrencia usan SQLite temporal o archivos temporales. No ejecutan descubrimientos ni modificaciones sobre inventarios reales.

## Despliegue

Esta aplicación requiere acceso al sistema y un proceso Python persistente. No es compatible con hosting compartido como Hostinger, GoDaddy o Bluehost.

Opciones compatibles:

1. Docker y Docker Compose: `deploy/docker-compose.yml`.
2. VPS Linux con supervisión: `deploy/supervisor.conf`.
3. Desarrollo o ejecución local en Windows.

Consultar `deploy/README.md` para la configuración completa.

## Documentación complementaria

- `ESTADO_PROYECTO.md`: estado actual y etapas verificadas.
- `GUIA_USUARIO.md`: guía funcional.
- `database/schema/README.md`: arquitectura de datos.
- `SECURITY-REVIEW.md`: riesgos y recomendaciones.
- `deploy/README.md`: despliegue.
