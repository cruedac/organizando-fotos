# Historial de versiones

## v1.0.0 · 29 de diciembre de 2026

Primera versión estable de Organizando Fotos para uso local. La etiqueta `v1.0.0` identifica el código de esta entrega. El desarrollo posterior continúa en `develop`.

### Funciones principales

- Inventario persistente por generaciones, trabajos reanudables, SHA-256, EXIF, análisis visual y navegación de archivos RAW, incluidos los Canon CRW.
- Explorador con actualización de ubicaciones, comparación entre disco e inventario, revisión de duplicados y organización de fotos con diario de movimientos.
- Racing con análisis local de dorsales, clasificación por campeonato, propuestas revisables, documentación oficial almacenada y entrenamiento con imágenes confirmadas.
- Estadísticas, filtros por temporada y piloto, gestión de carpetas omitidas y auditoría de cobertura.
- Calidad fotográfica, nueva navegación y progreso de las copias manuales SQLite.

### Actualización y recuperación

**Antes de ejecutar `git pull` o cambiar de rama en una instalación antigua**, guarda los datos fuera de la carpeta del repositorio. Algunos archivos de `data/` e `imports/` estaban versionados y Git puede retirarlos al actualizar el árbol de trabajo. Verifica la copia externa antes de continuar.

1. Anota la configuración de los trabajos y detenlos. Cierra la aplicación antes de copiar los datos locales.
2. Conserva por separado la base principal (por defecto `data/multimedia.db`), `data/dot_carreras.sqlite`, los modelos de `data/racing_training/` y tu configuración privada. Si existen archivos auxiliares de SQLite, conserva el conjunto completo con la aplicación cerrada.
3. Instala las dependencias de `requirements.txt` siguiendo el [README](README.md). El inicio prepara las tablas necesarias. Comprueba el inventario y los trabajos pendientes antes de reanudarlos.
4. Si necesitas volver a una versión anterior, recupera conjuntamente el código y los datos compatibles desde la copia previa.

La copia de Mantenimiento no incluye los archivos multimedia. Las propuestas del Dot pueden contener errores y requieren revisión. La descarga de documentación nueva requiere conexión a Internet.
