(() => {
    'use strict';
    const app = document.getElementById('multimedia-explorer');
    if (!app) return;

    const element = (id) => document.getElementById(`explorer-${id}`);
    const api = new URL('.', new URL(app.dataset.rootsUrl, location.href));
    const pageSize = 50;
    const types = {
        image: ['Fotografía', 'image'], video: ['Vídeo', 'film'],
        audio: ['Audio', 'music-note-beamed'], other: ['Otro', 'file-earmark'],
    };
    const states = {
        current: ['Procesado', 'success'], pending: ['Pendiente', 'secondary'],
        no_metadata: ['Sin datos relevantes', 'secondary'],
        outdated: ['Desactualizado', 'warning'], error: ['Error', 'danger'],
        not_applicable: ['No aplicable', 'secondary'],
    };
    const number = new Intl.NumberFormat('es', { maximumFractionDigits: 1 });
    const date = new Intl.DateTimeFormat('es', { dateStyle: 'short', timeStyle: 'short' });
    const nodes = new Map();
    let treeController;
    let scope;
    let restoring = false;

    function setupLayout() {
        const layout = app.querySelector('.explorer-layout');
        const sidebar = element('sidebar');
        const divider = element('divider');
        const toggle = element('toggle-tree');
        const key = 'multimedia-explorer-tree-width';
        const minimum = 180;
        const preferred = 280;
        let requestedWidth = preferred;
        let drag = null;
        try {
            const saved = Number(localStorage.getItem(key));
            if (Number.isFinite(saved) && saved >= minimum) requestedWidth = saved;
        } catch { /* The tree works with storage disabled. */ }

        function fit() {
            const maximum = Math.max(minimum, Math.min(520, Math.floor(layout.clientWidth * .45)));
            const width = Math.round(Math.max(minimum, Math.min(maximum, requestedWidth)));
            layout.style.setProperty('--explorer-width', `${width}px`);
            layout.style.setProperty('--explorer-top', `${Math.round(layout.getBoundingClientRect().top + scrollY)}px`);
            divider.setAttribute('aria-valuemax', maximum);
            divider.setAttribute('aria-valuenow', width);
            return width;
        }

        function save(width) {
            requestedWidth = width;
            try { localStorage.setItem(key, String(width)); } catch { /* Optional preference. */ }
        }

        divider.addEventListener('pointerdown', (event) => {
            if (event.button !== 0 || drag) return;
            drag = { id: event.pointerId, start: event.clientX, width: fit() };
            divider.focus();
            divider.setPointerCapture(event.pointerId);
            event.preventDefault();
        });
        divider.addEventListener('pointermove', (event) => {
            if (drag?.id !== event.pointerId) return;
            requestedWidth = drag.width + event.clientX - drag.start;
            fit();
        });
        function finish(event) {
            if (drag?.id !== event.pointerId) return;
            drag = null;
            save(fit());
        }
        divider.addEventListener('pointerup', finish);
        divider.addEventListener('lostpointercapture', finish);
        divider.addEventListener('keydown', (event) => {
            const width = Number(divider.getAttribute('aria-valuenow'));
            const sizes = { ArrowLeft: width - 16, ArrowRight: width + 16, Home: minimum, End: 520 };
            if (!(event.key in sizes)) return;
            event.preventDefault();
            requestedWidth = sizes[event.key];
            save(fit());
        });
        divider.addEventListener('dblclick', () => {
            requestedWidth = preferred;
            save(fit());
        });
        toggle.addEventListener('click', () => {
            const hidden = !sidebar.hidden;
            sidebar.hidden = hidden;
            divider.hidden = hidden;
            layout.dataset.treeHidden = hidden;
            toggle.setAttribute('aria-expanded', String(!hidden));
            toggle.textContent = hidden ? 'Mostrar árbol' : 'Ocultar árbol';
            fit();
        });
        const observer = new ResizeObserver(fit);
        observer.observe(app.querySelector('.explorer-header'));
        const navbar = document.querySelector('.navbar');
        if (navbar) observer.observe(navbar);
        observer.observe(element('notice'));
        observer.observe(element('update-panel'));
        window.addEventListener('resize', fit);
        fit();
    }

    function make(tag, label, className) {
        const node = document.createElement(tag);
        if (label !== undefined) node.textContent = label;
        if (className) node.className = className;
        return node;
    }

    function button(label, handler, className = 'btn btn-sm btn-outline-primary') {
        const node = make('button', label, className);
        node.type = 'button';
        node.addEventListener('click', handler);
        return node;
    }

    function formatDate(value, utc = false) {
        if (!value) return '—';
        const parsed = new Date(utc && !/(Z|[+-]\d\d:\d\d)$/.test(value) ? `${value}Z` : value);
        return Number.isNaN(parsed.getTime()) ? '—' : date.format(parsed);
    }

    function size(value) {
        if (value == null) return '—';
        const power = value > 0 ? Math.min(4, Math.floor(Math.log(value) / Math.log(1024))) : 0;
        return `${number.format(value / (1024 ** power))} ${['B', 'KiB', 'MiB', 'GiB', 'TiB'][power]}`;
    }

    function available(value) {
        return ({
            available: 'Disponible', offline: 'Desconectada', unavailable: 'No disponible',
            disconnected: 'Desconectada', checking: 'Comprobación en curso',
        })[value] || 'Disponibilidad desconocida';
    }

    async function read(path, params, signal) {
        const url = new URL(path, api);
        Object.entries(params).forEach(([key, value]) => {
            if (value != null) url.searchParams.set(key, value);
        });
        const timeout = AbortSignal.timeout(15000);
        const response = await fetch(url, {
            signal: AbortSignal.any([signal, timeout]), headers: { Accept: 'application/json' },
        });
        if (!response.ok) {
            const body = await response.json().catch(() => ({}));
            const error = new Error(`El servidor respondió con HTTP ${response.status}.`);
            error.generationChanged = response.status === 409 && body.error === 'generation_changed';
            throw error;
        }
        return response.json();
    }

    function message(error) {
        if (error.name === 'TimeoutError') return 'La consulta ha tardado demasiado. Puedes reintentar.';
        if (error instanceof TypeError) return 'No se pudo conectar con el servidor. Comprueba la conexión y reintenta.';
        return error.message;
    }

    function setStatus(name, text, retry = false) {
        element(`${name}-status`).textContent = text;
        element(`${name}-retry`).hidden = !retry;
    }

    function showNotice(text) {
        element('notice').textContent = text;
        element('notice').hidden = !text;
    }

    function folderParams(folder) {
        return { root_id: folder.root_id, generation: folder.generation };
    }

    function normalizedRelative(value) {
        return value.replaceAll('\\', '/').replace(/^\/+|\/+$/g, '');
    }

    function renderNode(folder, parent, expandable, root = null) {
        const item = make('li');
        const row = make('div', undefined, 'explorer-node');
        const select = button(undefined, () => selectFolder(folder), 'explorer-folder-button');
        const icon = make('i', undefined, 'bi bi-folder2');
        icon.setAttribute('aria-hidden', 'true');
        const label = make('span', undefined, 'explorer-folder-label');
        const name = make('span', folder.name, 'explorer-node-name');
        name.title = folder.name;
        label.append(name);
        select.append(icon, label);
        row.dataset.selected = String(scope?.folder.id === folder.id);
        if (row.dataset.selected === 'true') select.setAttribute('aria-current', 'location');
        select.disabled = folder.id == null;
        const children = make('ul');
        children.hidden = true;
        const status = make('div', undefined, 'explorer-branch-status');
        status.setAttribute('role', 'status');
        const more = button('Ver más carpetas', () => loadChildren(node));
        more.hidden = true;
        const retry = button('Reintentar carpetas', () => loadChildren(node));
        retry.hidden = true;
        const body = make('div');
        body.hidden = true;
        body.append(status, children, more, retry);
        const node = {
            folder, row, select, icon, children, status, more, retry, body, entries: [],
            loaded: false, cursor: null, pending: null,
        };
        if (expandable) {
            const toggle = button('▸', () => toggleNode(node, node.body.hidden), 'explorer-twisty');
            toggle.setAttribute('aria-label', `Desplegar ${folder.name}`);
            toggle.setAttribute('aria-expanded', 'false');
            node.toggle = toggle;
            row.append(toggle);
        } else {
            const indent = make('span', undefined, 'explorer-twisty');
            indent.setAttribute('aria-hidden', 'true');
            row.append(indent);
        }
        row.append(select);
        item.append(row);
        if (root) {
            const path = make('span', root.root_path, 'explorer-root-note');
            path.title = root.root_path;
            label.append(path);
            const state = available(root.availability_status);
            let note = root.consultable ? state : `${state}. Sin descubrimiento válido.`;
            if (root.consultable && ['offline', 'unavailable', 'disconnected'].includes(root.availability_status)) {
                note += '. Inventario consultable.';
            }
            if (root.last_checked_at) note += ` · ${formatDate(root.last_checked_at, true)}`;
            const disconnected = ['offline', 'unavailable', 'disconnected'].includes(root.availability_status);
            const statusNote = make('span', note, `explorer-root-note${disconnected ? ' explorer-offline' : ''}`);
            statusNote.title = note;
            label.append(statusNote);
        }
        item.append(body);
        parent.append(item);
        if (folder.id != null) nodes.set(folder.id, node);
        return node;
    }

    function toggleNode(node, open) {
        node.body.hidden = !open;
        node.toggle.textContent = open ? '▾' : '▸';
        node.toggle.setAttribute('aria-label', `${open ? 'Contraer' : 'Desplegar'} ${node.folder.name}`);
        node.toggle.setAttribute('aria-expanded', String(open));
        node.icon.classList.toggle('bi-folder2-open', open);
        node.icon.classList.toggle('bi-folder2', !open);
        if (open && !node.loaded) return loadChildren(node);
        return Promise.resolve();
    }

    function loadChildren(node) {
        if (node.pending) return node.pending;
        const signal = treeController.signal;
        node.status.textContent = 'Cargando carpetas…';
        node.more.hidden = true;
        node.retry.hidden = true;
        node.pending = (async () => {
            try {
                const page = await read(`folders/${node.folder.id}/children`, {
                    ...folderParams(node.folder), limit: pageSize, cursor: node.cursor,
                }, signal);
                if (signal.aborted) return;
                for (const folder of page.items) {
                    node.entries.push(renderNode(folder, node.children, folder.has_children));
                }
                node.loaded = true;
                node.cursor = page.next_cursor;
                node.children.hidden = false;
                node.more.hidden = !node.cursor;
                node.status.textContent = node.entries.length ? '' : 'Esta carpeta no tiene subcarpetas.';
            } catch (error) {
                if (signal.aborted) return;
                if (error.generationChanged && !restoring) {
                    recoverGeneration();
                } else {
                    node.status.textContent = error.generationChanged ?
                        'El inventario ha vuelto a cambiar. Reintenta la consulta.' : message(error);
                    node.retry.hidden = false;
                }
            } finally {
                node.pending = null;
            }
        })();
        return node.pending;
    }

    async function restoreFolder(root, previous, signal) {
        let current = root;
        const parts = normalizedRelative(previous.relative_path || '').split('/').filter(Boolean);
        for (let index = 0; index < parts.length && !signal.aborted; index += 1) {
            if (!current.toggle) break;
            await toggleNode(current, true);
            const relative = parts.slice(0, index + 1).join('/');
            let child = current.entries.find((node) => normalizedRelative(node.folder.relative_path) === relative);
            while (!child && current.cursor && !signal.aborted && current.retry.hidden) {
                await loadChildren(current);
                child = current.entries.find((node) => normalizedRelative(node.folder.relative_path) === relative);
            }
            if (!child) break;
            current = child;
        }
        return current.folder;
    }

    const update = element('update');
    const formUpdate = element('update-form');
    const rootChoice = element('update-root');
    const updateDialog = element('update-dialog');
    const detail = element('update-detail');
    const retryUpdate = element('update-retry');
    const storageKey = 'explorer.discoveryJob';
    let registered = [];
    let tracking = false;

    function updateStatus(text, busy) {
        tracking = busy;
        update.disabled = busy || !registered.length;
        element('update-panel').hidden = false;
        element('update-status').textContent = text;
    }

    rootChoice.onchange = () => {
        const root = registered.find(item => String(item.root_id) === rootChoice.value);
        element('update-range').textContent = root ? root.root_path +
            (root.include_subfolders || root.registered_subfolders ?
                ' · Incluye subcarpetas' : ' · Solo archivos directos, según la configuración del inventario') : '';
    };
    update.onclick = () => {
        rootChoice.replaceChildren(...registered.map(root => new Option(root.root_path, root.root_id)));
        if (scope) rootChoice.value = String(scope.folder.root_id);
        rootChoice.onchange();
        element('update-sha').checked = false;
        updateDialog.showModal();
    };
    element('update-cancel').onclick = () => updateDialog.close();

    async function monitorUpdate(id) {
        detail.href = formUpdate.dataset.detail.replace(/0$/, String(id));
        detail.hidden = false;
        retryUpdate.hidden = true;
        updateStatus('Consultando actualización…', true);
        try {
            const response = await fetch(formUpdate.dataset.url + '/' + id, {cache: 'no-store'});
            if (!response.ok) throw new Error('No se pudo consultar el trabajo.');
            const {job} = await response.json();
            const counts = job.root_path + ' · ' + job.folders_processed + '/' + job.folders_total +
                ' carpetas · ' + job.files_found + ' archivos';
            if (['pending', 'running', 'stopping'].includes(job.persisted_status) && job.status !== 'worker_lost') {
                updateStatus((job.status === 'stopping' ? 'Deteniendo' : 'Actualizando') + ' · ' + counts, true);
                setTimeout(() => monitorUpdate(id), 4000);
                return;
            }
            try { sessionStorage.removeItem(storageKey); } catch { /* Optional storage. */ }
            if (job.status !== 'completed') {
                updateStatus('Actualización sin completar · ' + counts + '. ' +
                    (job.error_message || 'Consulta el detalle del trabajo en Inventario.'), false);
                return;
            }
            const previous = scope?.folder;
            await loadRoots(previous, scope?.descendants);
            const moved = previous && scope && previous.root_id === job.root_id &&
                previous.relative_path !== scope.folder.relative_path;
            updateStatus('Inventario actualizado · ' + counts +
                (moved ? '. No se pudo recuperar la carpeta anterior. Mostrando ' + scope.folder.path : '') +
                (job.automatic_sha ? '. Consulta el progreso de SHA-256 en Inventario.' : ''), false);
        } catch (error) {
            updateStatus(message(error), false);
            retryUpdate.hidden = false;
            retryUpdate.onclick = () => monitorUpdate(id);
        }
    }

    formUpdate.onsubmit = async event => {
        event.preventDefault();
        if (tracking) return;
        const root = registered.find(item => String(item.root_id) === rootChoice.value);
        updateDialog.close();
        if (!root) return;
        detail.hidden = retryUpdate.hidden = true;
        updateStatus('Iniciando actualización de ' + root.root_path + '…', true);
        try {
            const response = await fetch(formUpdate.dataset.url, {
                method: 'POST', headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({root_id: root.root_id, path: root.root_path, operation: 'update',
                    sha_mode: element('update-sha').checked ? 'automatic' : 'manual'})
            });
            const result = await response.json();
            if (!response.ok) throw new Error(result.error || 'No se pudo iniciar la actualización.');
            try { sessionStorage.setItem(storageKey, String(result.job.id)); } catch { /* Continue polling. */ }
            monitorUpdate(result.job.id);
        } catch (error) {
            updateStatus(message(error) + ' Comprueba los trabajos en Inventario antes de reintentar.', false);
        }
    };

    async function loadRoots(previous = null, descendants = false) {
        treeController?.abort();
        scope?.controller.abort();
        scope = null;
        if (galleryToggle) galleryToggle.disabled = true;
        treeController = new AbortController();
        const signal = treeController.signal;
        nodes.clear();
        element('roots').replaceChildren();
        clearSummary();
        element('breadcrumbs').replaceChildren();
        clearFiles();
        clearSelection();
        element('descendants').disabled = true;
        setStatus('root', 'Cargando raíces…');
        setStatus('summary', 'Selecciona una carpeta.');
        setStatus('files', 'Selecciona una carpeta.');
        element('root-retry').onclick = () => loadRoots(previous, descendants);
        try {
            const { items } = await read('roots', {}, signal);
            if (signal.aborted) return;
            registered = items;
            update.disabled = tracking || !items.length;
            const roots = items.map((root) => renderNode({
                id: root.folder_id, root_id: root.root_id, generation: root.generation,
                name: root.label, path: root.root_path, relative_path: '',
            }, element('roots'), root.consultable, root));
            const first = roots.find((node) => node.folder.id != null);
            setStatus('root', items.length ? '' : 'No hay raíces registradas.');
            if (!first) {
                setStatus('files', 'El inventario aún no tiene carpetas consultables.');
                return;
            }
            const originalRoot = previous && roots.find((node) =>
                node.folder.root_id === previous.root_id && node.folder.id != null
            );
            const folder = originalRoot ? await restoreFolder(originalRoot, previous, signal) : first.folder;
            if (!signal.aborted && !scope) selectFolder(folder, descendants);
        } catch (error) {
            if (!signal.aborted) setStatus('root', message(error), true);
        }
    }

    async function recoverGeneration() {
        if (restoring) return;
        restoring = true;
        const previous = scope?.folder;
        const descendants = scope?.descendants;
        showNotice('El inventario ha cambiado. Se descartaron las páginas anteriores.');
        try {
            await loadRoots(previous, descendants);
        } finally {
            restoring = false;
        }
    }

    function selectFolder(folder, descendants = false) {
        if (scope?.folder.id === folder.id) return;
        scope?.controller.abort();
        const state = {
            folder, controller: new AbortController(), descendants, trail: [null],
            page: 0, selected: null,
        };
        scope = state;
        if (galleryToggle) galleryToggle.disabled = false;
        for (const node of nodes.values()) {
            const current = node.folder.id === folder.id;
            node.row.dataset.selected = String(current);
            if (current) node.select.setAttribute('aria-current', 'location');
            else node.select.removeAttribute('aria-current');
        }
        element('descendants').checked = descendants;
        element('descendants').disabled = true;
        element('breadcrumbs').replaceChildren();
        clearSelection();
        loadSummary(state);
        loadFiles(state, 0);
    }

    function coverage(counts, metadata = false) {
        if (!counts) return '—';
        const eligible = Object.entries(counts).filter(([state]) => state !== 'not_applicable')
            .reduce((sum, [, count]) => sum + count, 0);
        const complete = counts.current + (metadata ? counts.no_metadata : 0);
        return eligible ? `${complete} de ${eligible}` : 'No aplicable';
    }

    function summaryTable(columns, rows) {
        const table = make('table', undefined, 'table table-sm explorer-summary-metrics mb-0');
        const headings = table.createTHead().insertRow();
        for (const heading of columns) {
            const cell = make('th', heading);
            cell.scope = 'col';
            headings.append(cell);
        }
        const body = table.createTBody();
        for (const [label, ...values] of rows) {
            const row = body.insertRow();
            const cell = make('th', label);
            cell.scope = 'row';
            row.append(cell);
            for (const value of values) row.insertCell().textContent = value ?? '—';
        }
        return table;
    }

    function clearSummary() {
        element('summary').replaceChildren();
        element('summary-full').replaceChildren();
        element('summary-details').hidden = true;
    }

    function openAnalysis(data) {
        const dialog = element('analysis');
        const form = element('analysis-form');
        const fields = form.querySelector('fieldset');
        const process = element('process');
        const mode = element('mode');
        const start = element('start-analysis');
        const status = element('analysis-status');
        const consent = element('tree-consent');
        const folder = data.folder;
        const tree = data.accumulated.subfolders > 0;
        const jobs = new URL(element('inventory').href);
        jobs.search = new URLSearchParams({
            ...folderParams(folder), jobs_folder: folder.id, relative_path: folder.relative_path || ''
        });
        element('jobs').href = jobs.href;
        form.reset();
        fields.disabled = false;
        status.textContent = '';
        element('analysis-path').textContent = folder.path;
        element('analysis-scope').textContent = tree
            ? 'Se analizará esta carpeta y sus ' + data.accumulated.subfolders + ' subcarpetas.'
            : 'Solo se analizará esta carpeta.';
        consent.required = tree && !scope.descendants;
        element('confirm-tree').hidden = !consent.required;
        function update() {
            const visual = process.value === 'force_reanalysis';
            const counts = data.accumulated.coverage.sha;
            start.disabled = visual && (!counts.current || !data.accumulated.types.image);
            start.textContent = mode.value === 'force' ? 'Recalcular todo' : 'Calcular pendientes';
            element('analysis-note').textContent = visual
                ? 'Solo se analizan imágenes con SHA-256 vigente. Calcula primero el SHA-256 si falta.'
                : mode.value === 'force' ? 'Se repetirá el proceso para todos los archivos aplicables.'
                    : 'Se conservan los resultados vigentes y se reintentan los errores.';
        }
        form.onchange = update;
        update();
        form.onsubmit = async function submitAnalysis(event) {
            event.preventDefault();
            if (fields.disabled || start.disabled) return;
            const force = mode.value === 'force';
            const option = process.selectedOptions[0];
            if (force && !confirm('¿Recalcular ' + option.text + ' en ' + folder.path +
                (tree ? ' y sus subcarpetas' : '') + '?')) return;
            const body = { ...folderParams(folder), relative_path: folder.relative_path || '', [process.value]: force };
            if (process.value === 'force_rehash') {
                body.request_key = Array.from(crypto.getRandomValues(new Uint8Array(16)),
                    byte => byte.toString(16).padStart(2, '0')).join('');
            }
            fields.disabled = true;
            status.textContent = 'Iniciando trabajo…';
            try {
                const response = await fetch(option.dataset.url, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
                });
                const result = await response.json().catch(() => ({}));
                if (form.onsubmit !== submitAnalysis) return;
                if (!response.ok) throw new Error(result.blocker?.message || result.error || 'No se pudo iniciar el trabajo.');
                status.textContent = 'Trabajo #' + (result.job_id ?? result.job?.id) + ' iniciado. Consulta su progreso en «Ver trabajos».';
            } catch (error) {
                if (form.onsubmit !== submitAnalysis) return;
                status.textContent = error.message;
                fields.disabled = false;
            }
        };
        dialog.showModal();
    }

    function renderSummary(data) {
        const organizer = document.getElementById('open-organizer');
        if (organizer) {
            const url = new URL(organizer.href);
            url.searchParams.set('folder', data.folder.id);
            organizer.href = url.href;
        }
        const path = make('div', data.folder.path, 'explorer-path');
        const discovered = make('small', `Último descubrimiento: ${formatDate(data.folder.discovered_at || data.root.discovered_at, true)}`);
        const groups = [['Directos', data.direct], ['Acumulados', data.accumulated]];
        const metrics = [
            ['Archivos', (group) => group.files],
            ['Subcarpetas', (group) => group.subfolders],
            ['Tamaño ocupado', (group) => group.unknown_sizes ?
                `${group.unknown_sizes === group.files ? '—' : size(group.size_bytes)} (${group.unknown_sizes} sin tamaño)` : size(group.size_bytes)],
            ['SHA-256', (group) => coverage(group.coverage.sha)],
            ['Metadatos', (group) => coverage(group.coverage.metadata, true)],
            ['Análisis visual', (group) => coverage(group.coverage.visual)],
        ];
        const compact = make('div', undefined, 'explorer-summary-scroll');
        compact.append(summaryTable(
            ['Ámbito', ...metrics.map(([label]) => label)],
            groups.map(([label, group]) => [label, ...metrics.map(([, value]) => value(group))]),
        ));
        const detailedMetrics = [
            ...metrics.slice(0, 3),
            ...Object.entries(types).map(([type, [label]]) => [label, (group) => group.types[type]]),
            ...metrics.slice(3),
        ];
        const duplicates = make('a', 'Buscar duplicados', 'btn btn-sm btn-outline-primary ms-2');
        duplicates.href = app.dataset.duplicatesUrl + '?reference=folder-' + data.folder.id;
        duplicates.title = 'Comparar esta carpeta y sus subcarpetas con todo el inventario';
        const actions = [duplicates];
        if (element('analysis')) actions.push(button('Calcular / recalcular', () => openAnalysis(data),
            'btn btn-sm btn-outline-primary ms-2'));
        element('summary').replaceChildren(path, discovered, ...actions, compact);
        element('summary-full').replaceChildren(summaryTable(
            ['Datos', ...groups.map(([label]) => label)],
            detailedMetrics.map(([label, value]) => [label, ...groups.map(([, group]) => value(group))]),
        ));
        element('summary-details').hidden = false;
        element('breadcrumbs').replaceChildren(...data.breadcrumbs.map((crumb, index) => {
            const item = make('li', undefined, 'breadcrumb-item');
            if (index === data.breadcrumbs.length - 1) {
                item.textContent = crumb.name;
                item.setAttribute('aria-current', 'location');
            } else {
                item.append(button(crumb.name, () => selectFolder(crumb), 'btn btn-link p-0'));
            }
            return item;
        }));
    }

    async function loadSummary(state) {
        clearSummary();
        setStatus('summary', 'Cargando resumen…');
        element('summary-retry').onclick = () => loadSummary(state);
        try {
            const data = await read(`folders/${state.folder.id}/summary`, folderParams(state.folder), state.controller.signal);
            if (scope !== state) return;
            renderSummary(data);
            setStatus('summary', '');
            element('descendants').disabled = !data.root.include_subfolders;
        } catch (error) {
            if (scope !== state) return;
            if (error.generationChanged) recoverGeneration();
            else setStatus('summary', message(error), true);
        }
    }

    let gallery = false;
    const galleryToggle = element('toggle-gallery');
    const viewer = element('viewer');
    const original = element('original');
    const zoom = element('zoom');
    if (zoom) zoom.onclick = () => {
        zoom.textContent = original.classList.toggle('actual') ? 'Ajustar' : 'Tamaño real';
    };
    let photoIndex = 0;
    const previousPhoto = button('← Anterior', () => movePhoto(-1), 'btn btn-sm btn-outline-light text-nowrap');
    const nextPhoto = button('Siguiente →', () => movePhoto(1), 'btn btn-sm btn-outline-light text-nowrap');
    if (viewer) {
        const title = element('viewer-name');
        title.setAttribute('aria-live', 'polite');
        title.parentElement.classList.add('flex-wrap');
        title.after(previousPhoto, nextPhoto);
        viewer.onclose = () => {
            original.replaceChildren();
            element('gallery').children[photoIndex]?.focus();
        };
        document.addEventListener('keydown', event => {
            if (!viewer.open || event.altKey || event.ctrlKey || event.metaKey) return;
            if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
            event.preventDefault();
            movePhoto(event.key === 'ArrowLeft' ? -1 : 1);
        });
    }

    async function movePhoto(step) {
        if (!viewer.open || (step < 0 ? previousPhoto : nextPhoto).disabled) return;
        const state = scope;
        let index = photoIndex + step;
        if (index < 0 || index >= state.photos.length) {
            previousPhoto.disabled = nextPhoto.disabled = true;
            element('viewer-name').textContent = 'Cargando página…';
            const loaded = await loadFiles(state, state.page + step);
            if (!viewer.open || scope !== state) return;
            if (!loaded || !state.photos.length) {
                viewer.close();
                return;
            }
            index = step < 0 ? state.photos.length - 1 : 0;
        }
        showOriginal(index);
    }

    function imageUrl(file, kind) {
        const url = new URL(`files/${file.id}/${kind}`, api);
        url.search = new URLSearchParams(folderParams(file));
        return url.href;
    }

    function showOriginal(index) {
        photoIndex = index;
        const file = scope.photos[index];
        previousPhoto.disabled = index === 0 && scope.page === 0;
        nextPhoto.disabled = index === scope.photos.length - 1 && !scope.trail[scope.page + 1];
        element('viewer-name').textContent = file.location_name ? file.name + ' · ' + file.location_name : file.name;
        original.classList.remove('actual');
        zoom.textContent = 'Tamaño real';
        zoom.disabled = true;
        const image = make('img');
        image.alt = file.name;
        image.onclick = () => zoom.click();
        image.onload = () => {
            if (!original.contains(image)) return;
            original.replaceChildren(image);
            zoom.disabled = false;
        };
        image.onerror = () => {
            if (original.contains(image)) original.textContent = 'No se puede mostrar el original. Comprueba el formato y la disponibilidad del archivo.';
        };
        original.replaceChildren('Cargando original…', image);
        original.scrollTop = original.scrollLeft = 0;
        if (!viewer.open) viewer.showModal();
        image.src = imageUrl(file, 'original');
    }

    function renderGallery(files) {
        scope.photos = files;
        const cards = files.map((file, index) => {
            const card = button('', () => showOriginal(index), 'explorer-photo');
            const image = make('img');
            image.loading = 'lazy';
            image.decoding = 'async';
            image.alt = '';
            image.onerror = () => image.replaceWith(make('div', 'Miniatura no disponible'));
            image.src = imageUrl(file, 'thumbnail');
            card.append(image, file.name);
            if (file.location_name) card.append(make('small', file.location_name, 'd-block'));
            card.title = 'Ver original · ' + file.name;
            return card;
        });
        element('gallery').replaceChildren(...cards);
        element('gallery').hidden = !cards.length;
    }

    if (galleryToggle) galleryToggle.onclick = () => {
        if (!scope) return;
        gallery = !gallery;
        galleryToggle.textContent = gallery ? 'Ver lista' : 'Ver miniaturas';
        galleryToggle.setAttribute('aria-pressed', String(gallery));
        element('selection').closest('section').hidden = gallery;
        scope.trail = [null];
        loadFiles(scope, 0);
    };

    function clearFiles() {
        if (galleryToggle) {
            element('gallery').replaceChildren();
            element('gallery').hidden = true;
        }
        element('files').replaceChildren();
        element('table-wrap').hidden = true;
        element('pagination').hidden = true;
    }

    function clearSelection() {
        element('selection').textContent = 'Selecciona un archivo del listado.';
        element('selection-retry').hidden = true;
        delete app.dataset.selectedFileId;
        delete app.dataset.selectedRootId;
        delete app.dataset.selectedGeneration;
    }

    function badge(cell, status, analysis) {
        const [label, color] = states[status] || ['Sin información', 'secondary'];
        const badge = make('span', label, `badge bg-${color}${color === 'warning' ? ' text-dark' : ''}`);
        badge.setAttribute('aria-label', `${analysis}: ${label}`);
        cell.append(badge);
    }

    function renderFiles(files, state) {
        const fragment = document.createDocumentFragment();
        for (const file of files) {
            const row = make('tr');
            const [type, icon] = types[file.media_type] || types.other;
            const mark = make('i', undefined, `bi bi-${icon} me-1`);
            mark.setAttribute('aria-hidden', 'true');
            const select = button(file.name, (event) => {
                event.stopPropagation();
                selectFile(state, file, row);
            }, 'btn btn-link p-0 explorer-file-name');
            row.addEventListener('click', () => selectFile(state, file, row));
            select.setAttribute('aria-pressed', 'false');
            row.insertCell().append(mark, select);
            for (const field of [
                file.extension || '—', type, size(file.size_bytes), formatDate(file.modified_at),
                formatDate(file.captured_at),
                file.width != null && file.height != null ? `${file.width} × ${file.height}` : '—',
            ]) row.insertCell().textContent = field;
            badge(row.insertCell(), file.sha_state, 'SHA-256');
            badge(row.insertCell(), file.metadata_state, 'Metadatos');
            badge(row.insertCell(), file.visual_state, 'Análisis visual');
            const location = row.insertCell();
            if (file.has_gps && file.location_name === undefined) {
                location.textContent = 'GPS · Reinicia la aplicación para ver la localidad';
            } else {
                location.textContent = file.location_name || (file.has_gps ? 'GPS sin localidad cercana' : '—');
            }
            fragment.append(row);
        }
        element('files').replaceChildren(fragment);
    }

    async function loadFiles(state, index) {
        state.listController?.abort();
        state.detailController?.abort();
        const controller = new AbortController();
        state.listController = controller;
        const signal = AbortSignal.any([controller.signal, state.controller.signal]);
        state.selected = null;
        clearSelection();
        clearFiles();
        setStatus('files', 'Cargando archivos…');
        element('files-retry').onclick = () => loadFiles(state, index);
        try {
            const data = await read('files', {
                type: gallery ? 'image' : null,
                ...folderParams(state.folder), folder_id: state.folder.id,
                descendants: state.descendants ? 1 : 0, limit: pageSize, cursor: state.trail[index],
            }, signal);
            if (signal.aborted) return;
            state.page = index;
            state.trail.splice(index + 1);
            if (data.next_cursor) state.trail.push(data.next_cursor);
            if (gallery) renderGallery(data.items);
            else renderFiles(data.items, state);
            element('table-wrap').hidden = gallery || !data.items.length;
            element('pagination').hidden = !index && !data.next_cursor;
            element('prev').disabled = index === 0;
            element('next').disabled = !data.next_cursor;
            element('page').textContent = `Página ${index + 1}`;
            const unit = gallery ? 'imágenes' : 'archivos';
            setStatus('files', data.items.length ? `${data.items.length} ${unit} en esta página.`
                : gallery && !state.descendants && state.folder.has_children
                    ? 'No hay imágenes directas. Activa «Incluir subcarpetas» para ver las fotos de las carpetas interiores.'
                    : `No hay ${unit} en este ámbito.`);
            return true;
        } catch (error) {
            if (signal.aborted) return;
            if (error.generationChanged) recoverGeneration();
            else setStatus('files', message(error), true);
        }
    }

    async function selectFile(state, file, row) {
        state.detailController?.abort();
        const controller = new AbortController();
        state.detailController = controller;
        const signal = AbortSignal.any([controller.signal, state.controller.signal]);
        state.selected = file.id;
        const previous = element('files').querySelector('[data-selected="true"]');
        if (previous) {
            delete previous.dataset.selected;
            previous.querySelector('button').setAttribute('aria-pressed', 'false');
        }
        row.dataset.selected = 'true';
        row.querySelector('button').setAttribute('aria-pressed', 'true');
        app.dataset.selectedFileId = file.id;
        app.dataset.selectedRootId = file.root_id;
        app.dataset.selectedGeneration = file.generation;
        const area = element('selection');
        area.replaceChildren(make('strong', file.name), make('div', 'Cargando selección…'));
        element('selection-retry').hidden = true;
        element('selection-retry').onclick = () => selectFile(state, file, row);
        try {
            const detail = await read(`files/${file.id}`, {
                ...folderParams(state.folder), folder_id: state.folder.id,
                descendants: state.descendants ? 1 : 0,
            }, signal);
            if (signal.aborted || state.selected !== file.id) return;
            area.replaceChildren(
                make('strong', detail.name),
                ...(detail.location_name ? [make('div', detail.location_name)] : []),
                make('div', detail.path, 'explorer-path'),
                make('div', `${size(detail.size_bytes)} · ${available(detail.availability)}`),
            );
        } catch (error) {
            if (signal.aborted || state.selected !== file.id) return;
            if (error.generationChanged) recoverGeneration();
            else {
                area.replaceChildren(make('strong', file.name), make('div', message(error)));
                element('selection-retry').hidden = false;
            }
        }
    }

    element('descendants').addEventListener('change', (event) => {
        if (!scope) return;
        scope.descendants = event.target.checked;
        scope.trail = [null];
        loadFiles(scope, 0);
    });
    element('prev').addEventListener('click', () => {
        if (scope && scope.page > 0) loadFiles(scope, scope.page - 1);
    });
    element('next').addEventListener('click', () => {
        if (scope?.trail[scope.page + 1]) loadFiles(scope, scope.page + 1);
    });
    setupLayout();
    loadRoots().then(() => {
        let id;
        try { id = sessionStorage.getItem(storageKey); } catch { return; }
        if (id && /^[0-9]+$/.test(id)) monitorUpdate(id);
    });
})();
