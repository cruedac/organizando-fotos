(() => {
    const page = document.querySelector('[data-scan-actions]');
    if (!page) return;

    const feedback = document.getElementById('scanFeedback');
    const buttons = page.querySelectorAll('button, a.btn');
    const labels = {
        'Modo lista': 'Ver las carpetas en una tabla compacta con enlaces de consulta.',
        'Modo ampliado': 'Ver tarjetas con el estado, el progreso guardado y las estadísticas de cada escaneo.',
        'Modo avanzado': 'Añadir las acciones Actualizar, Eliminar y Comparar a la tabla.',
        'Detalle': 'Abrir las subcarpetas y los archivos del escaneo guardado.',
        'Buscar duplicados': 'Buscar copias exactas por SHA-256 en todo el inventario tomando esta carpeta como referencia.',
        'Editar': 'Abrir el formulario para modificar el resumen guardado.',
        'Actualizar': 'Volver a consultar SHA-256, EXIF y análisis visual en el inventario. No escanea el disco ni modifica la fecha del resumen.',
        'Eliminar': 'Eliminar el resumen guardado previa confirmación. Se conservan los archivos y el inventario.',
        'Comparar': 'Contrastar la carpeta del disco con el inventario para detectar archivos nuevos, modificados o ausentes sin guardar cambios.'
    };
    for (const button of buttons) {
        const help = labels[button.textContent.trim()];
        if (!help) continue;
        button.title = help;
        button.setAttribute('aria-description', help);
        if (window.bootstrap?.Tooltip) new bootstrap.Tooltip(button, {container: 'body', trigger: 'hover focus'});
    }

    function report(area, text, busy = false) {
        area.replaceChildren();
        if (busy) {
            const spinner = document.createElement('span');
            spinner.className = 'spinner-border spinner-border-sm me-2';
            spinner.setAttribute('aria-hidden', 'true');
            area.append(spinner);
        }
        area.append(text);
    }

    function result(row) {
        let area = row.querySelector('[data-result]');
        if (!area) {
            area = document.createElement('div');
            area.className = 'small text-break mt-2';
            area.dataset.result = '';
            area.setAttribute('role', 'status');
            row.querySelector('td, .card-body').append(area);
        }
        return area;
    }

    const names = {new_files: 'Archivos nuevos', new_folders: 'Carpetas nuevas',
        modified: 'Archivos modificados', missing_files: 'Archivos no encontrados',
        missing_folders: 'Carpetas no encontradas'};

    async function compare(info, area) {
        if (!info?.folder_id) throw new Error('No hay inventario completo de esta carpeta. Actualízalo desde el Explorador multimedia.');
        const url = new URL(page.dataset.changes.replace('/0/changes', '/' + info.folder_id + '/changes'), location.href);
        url.search = new URLSearchParams({root_id: info.root_id, generation: info.generation, descendants: 1});
        const response = await fetch(url, {cache: 'no-store'});
        if (!response.ok) throw new Error('No se pudo consultar la carpeta. Actualiza los indicadores y vuelve a intentarlo.');
        const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let pending = '';
        while (true) {
            const {done, value} = await reader.read();
            if (done) throw new Error('Comparación interrumpida.');
            const lines = (pending + value).split('\n');
            pending = lines.pop();
            for (const line of lines) {
                const data = JSON.parse(line);
                if (data.error) throw new Error(data.error);
                const counts = data.scanned + ' carpetas y ' + data.checked + ' archivos revisados.';
                if (!data.changes) {
                    report(area, 'Comparando… ' + counts, true);
                    continue;
                }
                report(area, counts + (data.recursive ? '' : ' Sin subcarpetas.'));
                for (const [key, name] of Object.entries(names)) {
                    const {count, paths} = data.changes[key];
                    if (!count) continue;
                    const group = document.createElement('details');
                    const title = document.createElement('summary');
                    title.textContent = name + ': ' + count + (count > paths.length ? ' (primeros ' + paths.length + ')' : '');
                    group.append(title);
                    for (const path of paths) {
                        const item = document.createElement('div');
                        item.textContent = path;
                        group.append(item);
                    }
                    area.append(group);
                }
                if (!area.querySelector('details')) area.append(' Sin diferencias.');
                return;
            }
        }
    }

    page.addEventListener('click', async event => {
        const button = event.target.closest('button, a.btn');
        if (!button) return;
        window.bootstrap?.Tooltip?.getInstance(button)?.hide();
        const label = button.textContent.trim();
        if (button.matches('[aria-pressed]')) {
            report(feedback, label + ' activo.');
            return;
        }
        const row = button.closest('tr, .scan-card');
        if (!row) return;
        const area = result(row);
        if (button.matches('a')) {
            if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            report(area, 'Abriendo ' + label.toLowerCase() + '…', true);
            window.addEventListener('pageshow', () => area.replaceChildren(), {once: true});
            return;
        }
        const id = row.querySelector('[data-scan-id]').dataset.scanId;
        const copies = [...page.querySelectorAll('[data-scan-id="' + id + '"]')].map(cell => cell.closest('tr, .scan-card'));
        const deleting = button.matches('.delete-btn');
        if (deleting && !confirm('¿Eliminar el resumen de ' + button.dataset.path +
            '? Los archivos del disco y el inventario se conservarán.')) {
            report(area, 'Eliminación cancelada.');
            return;
        }
        const controls = copies.flatMap(copy => [...copy.querySelectorAll('button')]);
        controls.forEach(control => control.disabled = true);
        const comparing = button.matches('[data-compare]');
        report(area, deleting ? 'Eliminando resumen…' : comparing ? 'Comparando con el disco…' : 'Actualizando indicadores…', true);
        try {
            if (deleting) {
                const response = await fetch(button.dataset.url, {method: 'DELETE'});
                if (response.status !== 204) throw new Error('No se pudo eliminar el resumen. Comprueba si hay escaneos vinculados.');
                copies.forEach(copy => (copy.matches('tr') ? copy : copy.parentElement).remove());
                report(feedback, 'Resumen eliminado. Se han conservado los archivos y el inventario.');
                return;
            }
            const info = await refreshScanInventory(id);
            if (comparing) await compare(info, area);
            else report(area, info ? 'Indicadores actualizados a las ' + new Date().toLocaleTimeString('es-ES') : 'Carpeta sin inventariar.');
        } catch (error) {
            report(area, error.message);
        } finally {
            controls.forEach(control => control.disabled = false);
        }
    });
})();
