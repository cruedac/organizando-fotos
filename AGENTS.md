# AGENTS.md — Organizando-Fotos

## Principios de desarrollo

- Responder en español.
- Priorizar simplicidad, rendimiento, fiabilidad y mantenibilidad.
- Reutilizar código existente antes de crear nuevas soluciones.
- Evitar refactorizaciones ajenas al objetivo solicitado.
- Limitar el análisis y las pruebas al alcance necesario.
- No ampliar una etapa sin autorización.
- Durante el desarrollo, resolver diagnóstico, diseño e implementación en una sola actuación cuando sea viable. Priorizar una solución directa y reutilizar el código existente.
- Validar desde la aplicación y reservar las pruebas automatizadas para operaciones críticas, persistencia, migraciones, concurrencia y protección de datos. Evitar repetir pruebas superadas, suites completas e instalaciones de prueba complejas sin justificación.
- Resolver con autonomía las decisiones técnicas menores. Evitar subdivisiones y autorizaciones intermedias innecesarias. Limitar el consumo de tokens y mantener breves los informes y la documentación.

## Entorno técnico

- Windows y Visual Studio Code.
- Python, Flask, SQLAlchemy, SQLite y JavaScript.
- Utilizar el entorno virtual existente.
- Priorizar carpetas locales, HDD y SSD externos.
- NAS y unidades de red como compatibilidad secundaria.

## Seguridad de los datos

- Los archivos multimedia originales son de solo lectura.
- Nunca eliminar, mover, renombrar ni modificar originales.
- Hasta la entrada en producción, priorizar una arquitectura limpia, simple y rápida. Eliminar código obsoleto y datos duplicados cuando conservar la compatibilidad con inventarios históricos regenerables añada complejidad o mantenimiento.
- El propietario efectuará manualmente el vaciado del inventario cuando sea necesario. Este criterio excluye los archivos originales, las decisiones manuales de revisión y cualquier dato ajeno al inventario.
- No ejecutar vaciados reales sin autorización.
- No modificar las tablas legacy photos_scan y photos_scan_summary sin autorización.
- No modificar .env ni exponer credenciales.

## Arquitectura multimedia

- Separar descubrimiento, SHA-256 y análisis visual.
- El descubrimiento no debe leer el contenido completo de los archivos.
- SHA-256 debe consumir el manifiesto persistente validado.
- Evitar enumeraciones redundantes de directorios.
- Reutilizar hashes válidos cuando corresponda.
- Mantener independientes las generaciones activa y candidata.
- Promover únicamente manifiestos completos y consistentes.
- No considerar eliminados archivos de unidades desconectadas.
- Los trabajos deben ser recuperables y reanudables.
- Al arrancar, la política predeterminada de recuperación es «Preguntar al iniciar». Solo se podrán reanudar trabajos interrumpidos con autorización expresa del usuario para cada trabajo seleccionado. Esta regla se aplica a descubrimiento, SHA-256, metadatos, análisis visual y futuras miniaturas.
- Conservar detenidos los trabajos parados voluntariamente y evitar duplicar workers que sigan activos. La recuperación de trabajos interrumpidos es independiente del inicio automático de SHA-256 tras un descubrimiento válido.
- No utilizar tamaño y mtime como prueba criptográfica de identidad.

## Control de versiones

- Comprobar el estado Git antes de modificar archivos.
- Preservar todos los cambios locales ajenos a la tarea.
- No ejecutar git add indiscriminadamente.
- No hacer commit, push ni cambiar de rama sin autorización.
- En cada checkpoint expresamente autorizado, crear el commit, publicarlo en GitHub con un push normal y comprobar que el HEAD local y el de la rama remota coinciden.
- No revertir cambios existentes sin autorización.
- Excluir bases de datos, logs y archivos temporales de los commits.

## Pruebas y validación

- Utilizar SQLite y archivos temporales para las pruebas.
- Ejecutar pruebas focalizadas sobre los cambios realizados.
- Evitar repetir baterías completas sin justificación.
- No ejecutar migraciones ni trabajos multimedia reales sin autorización.
- Comprobar la sintaxis de los archivos modificados cuando corresponda.
- Ejecutar git diff --check tras las modificaciones.

## Documentación
Consultar según las necesidades de la tarea:

- ESTADO_PROYECTO.md: estado y etapas de desarrollo.
- README.md: funcionamiento general.
- database/schema/README.md: arquitectura de datos.
- SECURITY-REVIEW.md: seguridad y riesgos conocidos.
- INFORME_APLICACION.html: documentación funcional.
No leer toda la documentación ni analizar todo el repositorio si la tarea no lo requiere.

Actualizar ESTADO_PROYECTO.md al completar una etapa, conservando las decisiones y resultados relevantes.

## Informe de entrega
Al finalizar una tarea, informar brevemente de:

- Archivos modificados.
- Funcionalidad implementada.
- Pruebas realizadas y resultados.
- Errores, riesgos y limitaciones.
- Decisiones adoptadas sin instrucciones explícitas.
No iniciar automáticamente la siguiente etapa.
