(() => {
    const byId = id => document.getElementById(id);
    const workspace = byId('inventoryDashboard');
    if (!workspace) return;

    const urls = workspace.dataset;
    const endpoints = JSON.parse(byId('inventoryEndpoints').textContent);
    const selector = byId('inventoryScope');
    const number = new Intl.NumberFormat('es-ES');
    const coverageByScope = new Map();
    const processLabels = { discovery: 'Archivos y carpetas', inventory: 'SHA-256', metadata: 'Metadatos EXIF', visual: 'Análisis visual' };
    const states = {
        pending: 'En espera', running: 'En ejecución', stopping: 'Deteniendo', stopped: 'Detenido',
        interrupted: 'Interrumpido', worker_lost: 'Interrumpido', identity_unverified: 'Identidad por verificar',
        stalled: 'Sin avance reciente', failed: 'Error', error: 'Error', completed: 'Completado',
        completed_with_errors: 'Completado con errores', cancelled: 'Cancelado'
    };
    const availability = { available: 'Disponible', unavailable: 'No disponible', offline: 'Desconectada', checking: 'En comprobación', unknown: 'Sin comprobar' };
    const generationLabel = { active: 'Activa', candidate: 'Candidata', historical: 'Histórica' };
    const active = job => ['pending', 'running', 'stopping'].includes(job.persisted_status || job.status);
    const jobKey = job => job.type + ' #' + job.id;
    const scopeKey = source => [source.root_id, source.relative_path].join('|');
    const versionedKey = source => [scopeKey(source), source.generation, source.descendants].join('|');
    const directSubtree = source => Boolean(source?.relative_path && source.has_children && !source.descendants);
    const jobUrl = (base, id) => base.replace(/\/0(?=\/|$)/, '/' + id);
    const format = value => value == null ? '—' : number.format(value);
    const date = value => {
        if (!value) return '—';
        const utc = /^\d{4}-\d{2}-\d{2}T/.test(value) && !/(?:Z|[+-]\d\d:\d\d)$/i.test(value);
        return new Date(utc ? value + 'Z' : value).toLocaleString('es-ES');
    };
    const elapsed = seconds => {
        if (seconds == null) return '—';
        const total = Math.max(0, Math.round(seconds));
        const hours = Math.floor(total / 3600);
        const minutes = Math.floor(total % 3600 / 60);
        return (hours ? hours + ' h ' : '') + (hours || minutes ? minutes + ' min ' : '') + total % 60 + ' s';
    };

    let catalog = [];
    let source = null;
    let tab = 'summary';
    let jobs = [];
    let locks = [];
    let jobsKnown = false;
    let jobRevision = '';
    let coverageChanged = true;
    let coverageError = '';
    let coverageRequestAt = 0;
    let timer;
    let view = new AbortController();
    let actionPending = false;
    let pollInProgress = null;
    let detailRequest;
    let browserRequest;
    let browserPath = '';

    function preference(key, value) {
        try {
            if (value !== undefined) localStorage.setItem(key, value);
            else return localStorage.getItem(key);
        } catch (_) {
            return null;
        }
    }

    async function request(url, { signal, body, method = 'GET', timeout = 12000 } = {}) {
        const deadline = AbortSignal.timeout(timeout);
        const response = await fetch(url, {
            method, signal: signal ? AbortSignal.any([signal, deadline]) : deadline,
            headers: body === undefined ? {} : { 'Content-Type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
            cache: 'no-store'
        }).catch(error => {
            if (deadline.aborted && !signal?.aborted) throw new Error('La consulta superó el tiempo de espera.');
            throw error;
        });
        const data = await response.json().catch(error => {
            if (deadline.aborted && !signal?.aborted) throw new Error('La consulta superó el tiempo de espera.');
            if (response.ok || signal?.aborted) throw error;
            return {};
        });
        if (!response.ok) {
            const error = new Error(data.blocker?.message || data.error || 'HTTP ' + response.status);
            error.status = response.status;
            throw error;
        }
        return data;
    }

    let coverageProgress = null;

    async function readInventoryStream(signal, url, onProgress) {
        const idle = new AbortController();
        let deadline;
        function resetDeadline() {
            clearTimeout(deadline);
            deadline = setTimeout(() => idle.abort(), 60000);
        }
        resetDeadline();
        try {
            const response = await fetch(url, {
                signal: AbortSignal.any([signal, idle.signal]), cache: 'no-store'
            });
            if (!response.ok) throw new Error('Error al leer el inventario (HTTP ' + response.status + ').');
            const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
            let pending = '';
            while (true) {
                const { value, done } = await reader.read();
                if (done || signal.aborted) break;
                resetDeadline();
                const lines = (pending + value).split('\n');
                pending = lines.pop();
                for (const line of lines) {
                    const data = JSON.parse(line);
                    if (data.error) throw new Error(data.error);
                    if (data.accumulated || data.changes) return data;
                    onProgress(data);
                }
            }
            throw new Error('Consulta interrumpida.');
        } catch (error) {
            if (idle.signal.aborted) throw new Error('La consulta lleva un minuto sin avanzar.');
            throw error;
        } finally {
            clearTimeout(deadline);
        }
    }

    function scopedUrl(base, type) {
        const params = new URLSearchParams({ root_id: source.root_id });
        if (source.folder_id != null) {
            params.set('folder_id', source.folder_id);
            params.set('generation', source.generation);
            params.set('descendants', source.descendants ? '1' : '0');
        }
        if (type) params.set('inventory', type);
        return (type ? jobUrl(base, source.folder_id) : base) + '?' + params;
    }

    function element(tag, text, className) {
        const item = document.createElement(tag);
        if (text != null) item.textContent = text;
        if (className) item.className = className;
        return item;
    }

    function button(text, callback, { disabled = false, secondary = false } = {}) {
        const item = element('button', text, 'btn btn-sm ' + (secondary ? 'btn-outline-secondary' : 'btn-outline-primary'));
        item.type = 'button';
        item.disabled = disabled;
        item.addEventListener('click', callback);
        return item;
    }

    function tell(message = '') {
        const note = byId('inventoryMessage');
        note.textContent = message;
        note.hidden = !message;
    }

    function progress(value, label) {
        const wrap = element('div', null, 'inventory-progress');
        const bar = element('div', null, 'progress');
        bar.setAttribute('role', 'progressbar');
        bar.setAttribute('aria-label', label);
        bar.setAttribute('aria-valuemin', '0');
        bar.setAttribute('aria-valuemax', '100');
        const fill = element('div', null, 'progress-bar');
        if (value != null) bar.setAttribute('aria-valuenow', value);
        fill.style.width = (value ?? 0) + '%';
        bar.append(fill);
        wrap.append(bar, element('small', value == null ? '—' : format(value) + ' %'));
        return wrap;
    }

    function scopeFromFolder(library, folder, descendants = true) {
        return {
            ...library, ...folder, root_id: library.root_id, label: library.label,
            folder_id: folder.id, discovered_at: library.discovered_at,
            descendants: Boolean(descendants && library.include_subfolders)
        };
    }

    async function loadCatalog(selected = source && { key: scopeKey(source), descendants: source.descendants }, signal) {
        const data = await request(urls.sources, { signal });
        if (signal?.aborted) return;
        catalog = data.items.map(root => ({
            ...root, relative_path: '', path: root.root_path, descendants: Boolean(root.include_subfolders)
        }));
        selector.replaceChildren(...catalog.map(root => new Option(root.label, String(root.root_id))));
        selector.disabled = actionPending || !catalog.length;
        if (!catalog.length) selector.append(new Option('Sin bibliotecas registradas', ''));
        let saved;
        try { saved = JSON.parse(preference('multimedia-inventory-selection')); } catch (_) { /* Invalid old value. */ }
        const remembered = typeof selected === 'string' ? { key: selected, descendants: true }
            : selected || saved || { key: preference('multimedia-inventory-scope'), descendants: true };
        const split = remembered.key?.indexOf('|') ?? -1;
        const root = catalog.find(item => String(item.root_id) === remembered.key?.slice(0, split)) || catalog[0];
        const relative = split >= 0 ? remembered.key.slice(split + 1) : '';
        if (relative && root?.include_subfolders && String(root.root_id) === remembered.key.slice(0, split)) {
            const params = new URLSearchParams({
                root_id: root.root_id, generation: root.generation, relative_path: relative
            });
            try {
                const folder = await request(urls.resolve + '?' + params, { signal });
                if (!signal?.aborted) selectScope(scopeFromFolder(root, folder, remembered.descendants));
                return;
            } catch (error) {
                if (signal?.aborted) return;
                selectScope(root);
                tell(error.status === 404 ? 'La subcarpeta guardada ya no está en el manifiesto activo.' : error.message);
                return;
            }
        }
        selectScope(root);
    }

    let treeController;
    function openScopeTree() {
        if (actionPending) return;
        const root = catalog.find(item => item.root_id === source?.root_id);
        if (!root?.folder_id || !root.include_subfolders) return;
        clearTimeout(timer);
        view.abort();
        coverageProgress = null;
        if (coverageChanged) coverageRequestAt = 0;
        const dialog = byId('inventoryScopeTree');
        const tree = byId('inventoryScopeBranches');
        tree.replaceChildren();
        treeController?.abort();
        treeController = new AbortController();
        const { signal } = treeController;
        const selectedPath = source.relative_path || '';

        function branch(parent, folder, rootBranch = false) {
            const name = rootBranch ? root.label : folder.name;
            const node = element('div');
            const row = element('div', null, 'scope-row');
            const icon = element('i', null, 'bi bi-folder2');
            icon.setAttribute('aria-hidden', 'true');
            const select = element('button', null, 'scope-name');
            select.type = 'button';
            select.title = folder.path || root.root_path;
            select.append(icon, element('span', name));
            select.onclick = () => {
                selectScope(rootBranch ? root : scopeFromFolder(root, folder));
                dialog.close();
            };
            const current = source.folder_id === folder.id;
            if (current) select.setAttribute('aria-current', 'location');
            const expandable = rootBranch || folder.has_children;
            const toggle = element(expandable ? 'button' : 'span', null, 'scope-arrow');
            row.append(toggle, select);
            node.append(row);
            parent.append(node);
            if (current && !rootBranch) select.scrollIntoView({ block: 'nearest' });
            if (expandable) {
                const body = element('div', null, 'scope-children');
                const list = element('div');
                const status = element('div', '', 'small');
                status.setAttribute('role', 'status');
                const more = button('Ver más carpetas', () => load(), { secondary: true });
                more.hidden = true;
                body.append(list, status, more);
                node.append(body);
                let cursor = null, loaded = false, pending = false;
                let restore = Boolean(selectedPath && (rootBranch || selectedPath.startsWith(folder.relative_path + '/')));
                async function load() {
                    if (pending || signal.aborted) return;
                    pending = true;
                    more.hidden = true;
                    status.textContent = 'Cargando carpetas…';
                    try {
                        const params = new URLSearchParams({ root_id: root.root_id, generation: root.generation });
                        if (cursor) params.set('cursor', cursor);
                        const data = await request(jobUrl(urls.children, folder.id) + '?' + params, { signal });
                        if (signal.aborted) return;
                        for (const child of data.items) {
                            if (selectedPath === child.relative_path || selectedPath.startsWith(child.relative_path + '/')) restore = false;
                            branch(list, child);
                        }
                        cursor = data.next_cursor;
                        loaded = true;
                        more.textContent = 'Ver más carpetas';
                        more.hidden = !cursor;
                        status.textContent = list.children.length ? '' : 'No hay subcarpetas en el inventario.';
                    } catch (error) {
                        if (signal.aborted) return;
                        restore = false;
                        status.textContent = error.message;
                        more.textContent = 'Reintentar';
                        more.hidden = false;
                    } finally {
                        pending = false;
                    }
                    if (restore && cursor && !body.hidden) load();
                }
                function expand(open) {
                    body.hidden = !open;
                    toggle.textContent = open ? '▾' : '▸';
                    toggle.setAttribute('aria-expanded', String(open));
                    toggle.setAttribute('aria-label', (open ? 'Contraer ' : 'Desplegar ') + name);
                    icon.className = open ? 'bi bi-folder2-open' : 'bi bi-folder2';
                    if (open && !loaded) load();
                }
                toggle.type = 'button';
                toggle.onclick = () => expand(body.hidden);
                expand(rootBranch || restore);
            }
        }

        branch(tree, { id: root.folder_id }, true);
        dialog.showModal();
    }

    const search = byId('inventorySearch');
    const results = byId('inventoryChanges');
    let searchController;
    const changeActions = element('div', null, 'd-flex flex-wrap gap-2 align-items-center mt-2');

    function renderChangeActions() {
        if (results.hidden || !results.contains(changeActions)) return;
        const job = bestJob('discovery');
        const viewJobs = () => button('Ver trabajos', () => showTab('jobs'), { secondary: true });
        const message = text => element('span', text, 'small');
        if (!jobsKnown || actionPending) {
            changeActions.replaceChildren(message('Comprobando el estado de los trabajos…'), viewJobs());
        } else if (job && active(job)) {
            changeActions.replaceChildren(message('Actualización #' + job.id + ' en curso.'), viewJobs());
        } else if (locks.length) {
            changeActions.replaceChildren(message('Otro trabajo impide actualizar el inventario en este momento.'), viewJobs());
        } else if (job?.resumable) {
            const resume = actionFor('discovery');
            resume.textContent = 'Reanudar actualización #' + job.id;
            changeActions.replaceChildren(message('Hay una actualización pendiente. Al reanudarla se conserva el avance.'),
                resume, viewJobs());
        } else {
            changeActions.replaceChildren(message('Para incorporar los cambios, revisa las opciones en Configuración → Archivos y carpetas.'),
                actionFor('discovery'));
        }
    }

    search.addEventListener('click', async () => {
        if (searchController) {
            searchController.abort();
            results.textContent = 'Búsqueda cancelada.';
            return;
        }
        const controller = new AbortController();
        searchController = controller;
        search.textContent = 'Cancelar búsqueda';
        results.hidden = false;
        results.textContent = 'Comparando archivos y carpetas con el inventario…';
        const counts = data => format(data.scanned) + ' carpetas y ' + format(data.checked) + ' archivos revisados';
        try {
            const url = scopedUrl(jobUrl(urls.changes, source.folder_id));
            const data = await readInventoryStream(controller.signal, url, update => {
                results.textContent = 'Buscando cambios · ' + counts(update);
            });
            if (controller.signal.aborted) return;
            results.textContent = counts(data) + (data.recursive ? '' : ' · Sin subcarpetas');
            const labels = {
                new_files: 'Archivos nuevos', new_folders: 'Carpetas nuevas',
                modified: 'Archivos con cambios de tamaño o fecha',
                missing_files: 'Archivos no encontrados', missing_folders: 'Carpetas no encontradas'
            };
            for (const [key, label] of Object.entries(labels)) {
                const { count, paths } = data.changes[key];
                if (!count) continue;
                const details = element('details');
                const limit = count > paths.length ? ' (se muestran ' + paths.length + ')' : '';
                details.append(element('summary', label + ' · ' + format(count) + limit));
                for (const path of paths) details.append(element('div', path, 'small ms-3'));
                results.append(details);
            }
            if (results.childElementCount) {
                results.append(changeActions);
                renderChangeActions();
            } else {
                results.append(element('div', 'Los archivos y las carpetas coinciden con el inventario.', 'small'));
            }
        } catch (error) {
            if (!controller.signal.aborted) results.textContent = error.message;
        } finally {
            if (controller === searchController) {
                searchController = null;
                search.textContent = 'Buscar cambios';
            }
        }
    });

    function selectScope(next) {
        searchController?.abort();
        searchController = null;
        results.hidden = true;
        search.textContent = 'Buscar cambios';
        search.disabled = !next?.folder_id;
        source = next || null;
        jobs = [];
        locks = [];
        jobsKnown = false;
        jobRevision = '';
        coverageChanged = true;
        coverageRequestAt = 0;
        coverageError = '';
        byId('inventoryJobsStatus').textContent = '';
        tell();
        if (source) {
            selector.value = String(source.root_id);
            preference('multimedia-inventory-selection', JSON.stringify({
                key: scopeKey(source), descendants: source.descendants
            }));
            preference('multimedia-inventory-scope', scopeKey(source));
            const key = versionedKey(source);
            if (!coverageByScope.has(key)) {
                try {
                    const saved = JSON.parse(sessionStorage.getItem('inventory-last-coverage'));
                    if (saved?.key === key) coverageByScope.set(key, saved.data);
                } catch (_) {
                    // Coverage remains available without browser storage.
                }
            }
        }
        byId('inventoryScopeMode').disabled = !source?.folder_id || !source.include_subfolders;
        byId('inventoryScopeMode').value = source?.relative_path ? 'folder' : 'library';
        byId('inventorySelectFolder').hidden = !source?.relative_path;
        byId('inventoryDescendantsLabel').hidden = !source?.relative_path || !source.include_subfolders || !source.has_children;
        byId('inventoryDescendants').checked = Boolean(source?.descendants);
        byId('inventoryScopeDetails').textContent = source ? [
            source.path, source.relative_path ? (source.descendants ? 'Subcarpeta con descendientes' : 'Solo esta subcarpeta')
                : source.include_subfolders ? 'Biblioteca completa con subcarpetas' : 'Raíz del manifiesto',
            availability[source.availability_status] || 'Sin comprobar',
            source.folder_id != null ? 'Generación activa ' + source.generation : 'Sin manifiesto activo',
            source.discovered_at ? 'Última actualización del inventario ' + date(source.discovered_at) : null,
        ].filter(Boolean).join(' · ') : 'Registra una ubicación en Configuración.';
        byId('inventorySubfolders').checked = source?.registered_subfolders ?? true;
        byId('inventoryShaMode').value = source && preference('inventory-sha-mode-' + source.root_id) === 'automatic'
            ? 'automatic' : 'manual';
        restart();
    }

    function showTab(next) {
        if (tab === next) return;
        tab = next;
        for (const trigger of workspace.querySelectorAll('[data-tab]')) {
            const selected = trigger.dataset.tab === next;
            trigger.classList.toggle('active', selected);
            trigger.setAttribute('aria-selected', String(selected));
            trigger.tabIndex = selected ? 0 : -1;
            byId('inventory-' + trigger.dataset.tab).hidden = !selected;
        }
        restart();
    }

    function bestJob(type) {
        const compatible = jobs.filter(job => job.type === type &&
            job.scope_relation === 'exact');
        return compatible.find(active) || compatible.find(job => job.resumable);
    }

    function processCounts(totals, type) {
        return type === 'visual' ? totals?.visual_eligible_coverage
            : totals?.coverage[type === 'inventory' ? 'sha' : type];
    }

    function actionFor(type, totals) {
        if (!source) return null;
        const job = bestJob(type);
        const allowed = jobsKnown && !actionPending;
        if (job && active(job)) {
            return job.stoppable ? button('Detener', () => changeJob(job, 'stop'), { disabled: !allowed })
                : element('small', states[job.status] || 'En curso');
        }
        if (job?.resumable) {
            return button('Reanudar #' + job.id, () => changeJob(job, 'resume'), { disabled: !allowed || locks.length > 0 });
        }
        if (type === 'discovery') {
            if (!source.folder_id) return button('Crear inventario', () => start(type), { disabled: !allowed || locks.length > 0 });
            return button('Actualizar inventario', () => {
                showTab('settings');
                byId('inventoryUpdateDiscovery').focus();
            });
        }
        if (directSubtree(source)) return element('small', 'Para iniciar, incluye los descendientes.');
        if (!source.folder_id || (type === 'visual' && urls.visualEnabled !== 'true')) return null;
        const eligible = type === 'visual' ? totals?.visual_applicable : null;
        const counts = processCounts(totals, type);
        const incomplete = counts && counts.pending + counts.outdated + counts.error > 0;
        if (type === 'visual' && eligible === 0) return element('small', 'Disponible después de calcular SHA-256.');
        if (counts && !incomplete) return null;
        return button('Analizar pendientes', () => start(type), { disabled: !allowed || locks.length > 0 });
    }

    function renderCoverage() {
        const cardList = byId('inventoryCoverage');
        const record = source && coverageByScope.get(versionedKey(source));
        const totals = record?.accumulated;
        for (const [id, value] of Object.entries(coverageProgress ? {
            folders: coverageProgress.folders, files: coverageProgress.files, media: coverageProgress.media
        } : {
            folders: totals ? totals.subfolders + 1 : null,
            files: totals?.files,
            media: totals ? totals.files - totals.types.other : null
        })) byId('inventory-count-' + id).textContent = format(value);

        let status = 'Selecciona una biblioteca para consultar el resumen.';
        if (source?.folder_id) {
            if (coverageProgress) status = 'Calculando cobertura ' + format(coverageProgress.processed) +
                ' de ' + format(coverageProgress.files) + ' archivos' + (record ? ' · Última lectura ' + date(record.read_at) : '');
            else if (coverageError) status = record
                ? 'Datos desactualizados · última lectura ' + date(record.read_at) + ' · ' + coverageError
                : 'Resumen no disponible · ' + coverageError;
            else if (record) status = (coverageChanged ? 'Actualizando · última lectura ' : 'Datos leídos ') + date(record.read_at);
            else status = 'Cargando resumen…';
        } else if (source) status = 'Completa el inventario para consultar el resumen.';
        byId('inventoryCoverageStatus').textContent = status + (locks.length ? ' · Hay trabajo en curso en «Trabajos».' : '');
        const meter = byId('inventoryCoverageProgress');
        if (source?.folder_id && coverageProgress?.files > 0) {
            const percent = Math.floor(1000 * coverageProgress.processed / coverageProgress.files) / 10;
            meter.replaceChildren(progress(percent, 'Progreso del cálculo de cobertura'));
        } else {
            meter.replaceChildren();
        }
        byId('inventoryRefresh').disabled = !source?.folder_id;

        cardList.replaceChildren();
        for (const [type, label] of Object.entries(processLabels)) {
            const card = element('article', null, 'inventory-result');
            const job = bestJob(type);
            const counts = processCounts(totals, type);
            const applicable = type === 'visual' ? totals?.visual_applicable
                : counts ? totals.files - counts.not_applicable : null;
            const valid = counts ? counts.current + counts.no_metadata : null;
            const percent = type === 'discovery' ? (totals ? 100 : null)
                : applicable > 0 ? Math.round(valid / applicable * 1000) / 10 : null;
            const statusName = job ? states[job.status] || job.status : type === 'discovery' && totals ? 'Completado'
                : counts ? (applicable === 0 ? 'Sin archivos aplicables' : percent === 100 ? 'Al día' : 'Pendiente de análisis')
                : 'Sin datos disponibles';
            card.append(element('h2', label), element('strong', statusName));
            const figures = element('div', null, 'small inventory-metrics');
            if (type === 'discovery' && totals) {
                for (const value of [format(totals.files) + ' archivos registrados', '0 pendientes']) figures.append(element('span', value));
            }
            if (type === 'discovery' && job?.files_with_errors) {
                figures.append(element('span', format(job.files_with_errors) + ' carpetas con errores en el trabajo #' + job.id));
            }
            if (counts) {
                const values = [format(applicable) + ' aplicables', format(counts.current) + ' válidos',
                    format(counts.pending) + ' pendientes'];
                if (counts.outdated) values.push(format(counts.outdated) + ' desactualizados');
                if (counts.error) values.push(format(counts.error) + ' errores');
                if (type === 'metadata') values.push(format(counts.no_metadata) + ' sin metadatos',
                    format(totals.metadata_warnings) + ' advertencias');
                if (type === 'visual') {
                    if (totals.types.image != null) values.push(format(totals.types.image) + ' imágenes registradas');
                    if (totals.visual_outside_scope) {
                        values.push(format(totals.visual_outside_scope) + ' resultados previos sin SHA vigente');
                    }
                }
                for (const value of values) figures.append(element('span', value));
            }
            const stamp = type === 'discovery' ? source?.discovered_at
                : totals?.last_result_at[type === 'inventory' ? 'sha' : type];
            card.append(figures, progress(percent, 'Cobertura de ' + label), element('small', 'Último resultado ' + date(stamp)));
            const actions = element('div', null, 'inventory-result-actions');
            const primary = actionFor(type, totals);
            if (primary) actions.append(primary);
            const problem = jobs.find(item => item.type === type &&
                (type === 'discovery' || item.path === source?.path) && (item.files_with_errors || item.error_message));
            if (problem) {
                actions.append(button('Consultar errores', () => showJobDetail(problem, true), { secondary: true }));
            }
            card.append(actions);
            cardList.append(card);
        }
    }

    function jobRow(job) {
        const row = element('article', null, 'inventory-panel inventory-job');
        const name = element('div');
        name.append(element('strong', processLabels[job.type] + ' #' + job.id),
            element('div', (states[job.status] || job.status) + ' · ' + ({exact: 'Ámbito seleccionado', ancestor: 'Ámbito superior', descendant: 'Ámbito inferior'}[job.scope_relation]) +
                ' · Generación ' + (job.generation ?? '—') + ' ' +
                generationLabel[job.generation_scope].toLowerCase(), 'small inventory-muted'));
        if (job.path && source && job.path !== source.path) name.append(element('div', job.path, 'small text-break'));
        const info = element('div');
        const unit = job.type === 'discovery' ? 'carpetas procesadas'
            : job.type === 'visual' ? 'imágenes revisadas' : 'archivos revisados';
        info.append(progress(job.percent, processLabels[job.type] + ' #' + job.id),
            element('div', format(job.files_processed) + ' ' + unit + ' · ' + format(job.files_pending) + ' pendientes', 'small'),
            element('div', elapsed(job.elapsed_seconds) + ' transcurridos · estimado ' + elapsed(job.eta_seconds) +
                ' · ' + format(job.speed) + '/s', 'small inventory-muted'));
        if (job.files_reused != null) {
            const calculated = {
                inventory: 'SHA-256 calculados', metadata: 'lecturas EXIF', visual: 'imágenes analizadas'
            };
            info.append(element('div', format(job.files_reused) + ' resultados reutilizados · ' +
                format(job.files_calculated) + ' ' + calculated[job.type] +
                ' · ' + format(job.files_with_errors) + ' errores', 'small'));
        }
        const actions = element('div', null, 'inventory-job-actions');
        if (job.stoppable && job.scope_relation === 'exact') actions.append(button('Detener', () => changeJob(job, 'stop'), { disabled: actionPending || !jobsKnown }));
        else if (job.resumable && job.scope_relation === 'exact') actions.append(button('Reanudar', () => changeJob(job, 'resume'), { disabled: actionPending || !jobsKnown || locks.length > 0 }));
        if (job.files_with_errors || job.error_message) {
            actions.append(button('Consultar errores', () => showJobDetail(job, true), { secondary: true }));
        }
        actions.append(button('Detalles técnicos', () => showJobDetail(job, false), { secondary: true }));
        row.append(name, info, actions);
        return row;
    }

    function renderJobs() {
        const priority = jobs.filter(job => active(job) || job.resumable).sort((a, b) => Number(active(b)) - Number(active(a)));
        const history = jobs.filter(job => !priority.includes(job));
        byId('inventoryCurrentJobs').replaceChildren(...priority.map(jobRow));
        if (!priority.length) byId('inventoryCurrentJobs').append(element('p',
            jobsKnown ? 'No hay trabajos activos ni pendientes de continuar.' : source ? 'Consultando trabajos…' : 'Selecciona una biblioteca.'));
        byId('inventoryHistoryJobs').replaceChildren(...history.map(jobRow));
        byId('inventoryHistoryCount').textContent = history.length ? ' (' + history.length + ')' : '';
        byId('inventoryHistory').hidden = !history.length;
    }

    function renderSettings() {
        const disabled = actionPending || !source;
        byId('inventorySaveDiscovery').disabled = disabled;
        byId('inventorySubfolders').disabled = disabled;
        byId('inventoryShaMode').disabled = disabled;
        byId('inventoryUpdateDiscovery').disabled = disabled || !jobsKnown || locks.length > 0 || Boolean(bestJob('discovery')?.resumable);
        byId('inventoryUpdateDiscovery').textContent = source?.folder_id ? 'Actualizar inventario' : 'Crear inventario';
        byId('inventoryVerify').disabled = disabled || !jobsKnown || locks.length > 0 || !source?.folder_id;
        for (const trigger of workspace.querySelectorAll('[data-force]')) trigger.disabled = byId('inventoryVerify').disabled || directSubtree(source);
    }

    function draw() {
        if (tab === 'summary') {
            renderCoverage();
            renderChangeActions();
        }
        if (tab === 'jobs') renderJobs();
        if (tab === 'settings') renderSettings();
    }

    function restart() {
        clearTimeout(timer);
        view.abort();
        coverageProgress = null;
        if (coverageChanged) coverageRequestAt = 0;
        view = new AbortController();
        draw();
        if (pollInProgress) pollInProgress.finally(() => schedule(0));
        else schedule(0);
    }

    function schedule(delay) {
        clearTimeout(timer);
        if (!source || actionPending || pollInProgress || byId('inventoryScopeTree').open) return;
        const signal = view.signal;
        timer = setTimeout(() => {
            pollInProgress = poll(signal).finally(() => {
                pollInProgress = null;
                if (!signal.aborted && tab !== 'settings') {
                    schedule(jobs.some(active) || locks.length ? 3000 : 15000);
                }
            });
        }, delay);
    }

    async function poll(signal) {
        if (signal.aborted || !source) return;
        try {
            const state = await request(scopedUrl(urls.jobs), { signal });
            if (signal.aborted) return;
            if (state.generation !== source.generation) {
                await loadCatalog({ key: scopeKey(source), descendants: source.descendants }, signal);
                return;
            }
            const relevant = state.jobs.filter(job => job.scope_relation !== 'descendant' || source.descendants);
            const revision = relevant.map(job => [job.type, job.id, job.status, job.files_processed, job.files_with_errors].join(':')).join('|');
            const finished = relevant.some(job => !active(job) && jobs.some(previous => jobKey(previous) === jobKey(job) && active(previous)));
            const cached = coverageByScope.get(versionedKey(source));
            if (!jobsKnown && cached?.revision === revision && Date.now() - cached.received < 60000) {
                coverageChanged = false;
            } else {
                coverageChanged ||= revision !== jobRevision;
            }
            if (finished) coverageRequestAt = 0;
            jobRevision = revision;
            jobsKnown = true;
            jobs = state.jobs;
            locks = state.locks;
            byId('inventoryJobsStatus').textContent = 'Actualizado ' + date(new Date().toISOString());
            draw();
        } catch (error) {
            if (signal.aborted) return;
            if (error.status === 409) {
                try { await loadCatalog({ key: scopeKey(source), descendants: source.descendants }, signal); } catch (catalogError) { if (!signal.aborted) tell(catalogError.message); }
                return;
            }
            jobsKnown = false;
            byId('inventoryJobsStatus').textContent = 'Estado desactualizado · ' + error.message;
            if (tab !== 'jobs') tell('No se pudo consultar el estado de los trabajos. ' + error.message);
            draw();
        }
        if (tab !== 'summary' || signal.aborted || !source.folder_id) return;
        const key = versionedKey(source);
        if ((!coverageByScope.has(key) || coverageChanged || coverageError) && Date.now() - coverageRequestAt >= 30000) {
            coverageRequestAt = Date.now();
            try {
                const data = await readInventoryStream(signal, scopedUrl(urls.coverage, '1') + '&stream=1', update => {
                    coverageProgress = update;
                    renderCoverage();
                });
                if (signal.aborted) return;
                coverageProgress = null;
                data.revision = jobRevision;
                data.received = Date.now();
                coverageByScope.set(key, data);
                try {
                    sessionStorage.setItem('inventory-last-coverage', JSON.stringify({ key, data }));
                } catch (_) {
                    // The in-memory snapshot is still available.
                }
                coverageChanged = false;
                coverageError = '';
                draw();
            } catch (error) {
                if (!signal.aborted) {
                    coverageProgress = null;
                    coverageError = error.message;
                    draw();
                }
            }
        }
    }

    async function perform(task, { after = 'jobs', reselect = false } = {}) {
        if (actionPending) return;
        actionPending = true;
        selector.disabled = true;
        tell();
        restart();
        const originalScope = source && { key: scopeKey(source), descendants: source.descendants };
        try {
            const result = await task();
            if (reselect) await loadCatalog(result?.id ? result.id + '|' : originalScope);
            if (after) showTab(after);
            coverageChanged = true;
            coverageRequestAt = 0;
        } catch (error) {
            tell(error.message);
        } finally {
            actionPending = false;
            selector.disabled = !catalog.length;
            restart();
        }
    }

    function changeJob(job, operation) {
        return perform(() => request(jobUrl(endpoints[job.type][operation], job.id), {
            method: 'POST', timeout: 90000
        }));
    }

    let shaRequest = null;
    function start(type, force = false, operation = 'update') {
        if (!source || (type !== 'discovery' && !source.folder_id)) return;
        if (type !== 'discovery' && directSubtree(source)) {
            tell('Para iniciar este análisis con los workers actuales, incluye los descendientes.');
            return;
        }
        if ((force || operation === 'verify') && !window.confirm(
            operation === 'verify' ? '¿Iniciar una verificación completa del ámbito seleccionado?'
                : '¿Forzar el recálculo de ' + processLabels[type] + '?'
        )) return;
        let body;
        if (type === 'discovery') {
            body = { root_id: source.root_id, path: source.path, operation, sha_mode: byId('inventoryShaMode').value };
        } else {
            body = { root_id: source.root_id, generation: source.generation, relative_path: source.relative_path };
            if (type === 'metadata') body.force = force;
            if (type === 'visual') body.force_reanalysis = force;
            if (type === 'inventory') {
                body.force_rehash = force;
                const requestScope = JSON.stringify(body);
                if (shaRequest?.scope !== requestScope) {
                    const bytes = crypto.getRandomValues(new Uint8Array(16));
                    shaRequest = { scope: requestScope, key: Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('') };
                }
                body.request_key = shaRequest.key;
            }
        }
        return perform(async () => {
            const data = await request(endpoints[type].start, { method: 'POST', body, timeout: 180000 });
            if (type === 'inventory' && shaRequest?.key === body.request_key) shaRequest = null;
            return data;
        });
    }

    async function showJobDetail(job, errorsOnly) {
        const dialog = byId('inventoryJobDetail');
        const container = byId('inventoryJobDetailBody');
        detailRequest?.abort();
        detailRequest = new AbortController();
        const { signal } = detailRequest;
        byId('inventoryJobDetailTitle').textContent =
            (errorsOnly ? 'Errores de ' : 'Detalles de ') + processLabels[job.type] + ' #' + job.id;
        container.replaceChildren(element('p', 'Cargando…'));
        if (!dialog.open) dialog.showModal();
        try {
            const response = await request(jobUrl(endpoints[job.type].detail, job.id), { signal });
            if (signal.aborted) return;
            const data = response.job || response;
            const message = data.diagnostic?.message || data.error_message || job.error_message;
            container.replaceChildren();
            if (message) container.append(element('p', message));
            const technical = element('details');
            technical.open = true;
            if (!errorsOnly) {
                technical.append(element('summary', 'Proceso y registro de actividad'));
                container.append(technical);
            }
            if (job.type === 'discovery') {
                const link = element('a', 'Ver detalles del registro de archivos');
                link.href = jobUrl(urls.discoveryDetail, job.id);
                container.append(link);
            }
            if (!errorsOnly) {
                const values = [
                    ['PID', data.worker_pid], ['Último heartbeat', data.heartbeat_at || data.last_activity_at],
                    ['Checkpoint', data.checkpoint_at || data.last_checkpoint_at || data.last_confirmed_batch],
                    ['Fase', data.phase || data.diagnostic?.phase], ['Código SQLite', data.diagnostic?.sqlite_name]
                ];
                const details = element('dl', null, 'mb-2');
                for (const [label, value] of values) {
                    if (value != null) details.append(element('dt', label), element('dd', value));
                }
                if (details.children.length) technical.append(details);
            }
            if (job.type === 'metadata' && errorsOnly) {
                const list = element('ul', null, 'mt-2');
                const more = button('Ver más errores', () => loadErrors(next), { secondary: true });
                let next;
                const loadErrors = async after => {
                    more.disabled = true;
                    try {
                        const result = await request(jobUrl(urls.metadataErrors, job.id) + '?after=' + after, { signal });
                        if (signal.aborted) return;
                        for (const error of result.errors) {
                            const item = element('li');
                            const file = 'Archivo #' + error.file_id;
                            if (job.generation_scope === 'active') {
                                const link = element('a', file);
                                link.href = jobUrl(urls.metadataFile, error.file_id);
                                item.append(link);
                            } else item.append(file);
                            item.append(' · ' + error.code);
                            list.append(item);
                        }
                        next = result.next_after;
                        more.hidden = next == null;
                        more.disabled = false;
                    } catch (error) {
                        if (!signal.aborted) {
                            container.append(element('p', error.message));
                            more.disabled = false;
                        }
                    }
                };
                container.append(list, more);
                await loadErrors(0);
            } else if (job.type !== 'metadata') {
                const eventUrl = jobUrl(urls.events.replace('/inventory/0', '/' + job.type + '/0'), job.id);
                const result = await request(eventUrl + '?limit=10', { signal });
                if (signal.aborted) return;
                const events = errorsOnly ? result.events.filter(event => /error|lost/.test(event.event)) : result.events;
                if (events.length) {
                    const list = element('ul', null, 'mt-2');
                    for (const event of events) list.append(element('li', [
                        date(event.timestamp), event.event, event.phase, event.message
                    ].filter(Boolean).join(' · ')));
                    (errorsOnly ? container : technical).append(list);
                }
            }
            if (!container.children.length) container.append(element('p', 'Sin incidencias registradas.'));
        } catch (error) {
            if (!signal.aborted) container.replaceChildren(element('p', error.message));
        }
    }

    async function browse(path = '') {
        browserRequest?.abort();
        browserRequest = new AbortController();
        const { signal } = browserRequest;
        const list = byId('inventoryBrowserItems');
        list.replaceChildren();
        byId('inventoryBrowserPath').textContent = 'Cargando…';
        byId('inventoryBrowserUse').disabled = true;
        byId('inventoryBrowserUp').disabled = true;
        try {
            const data = await request(path ? urls.directories + '?' + new URLSearchParams({ path }) : urls.drives, { signal });
            if (signal.aborted) return;
            browserPath = path ? data.path : '';
            byId('inventoryBrowserPath').textContent = browserPath || 'Unidades disponibles';
            byId('inventoryBrowserUse').disabled = !browserPath;
            byId('inventoryBrowserUp').disabled = !browserPath;
            for (const item of data.directories || data.drives || []) {
                const option = button(item.name, () => browse(item.path), { secondary: true });
                option.classList.add('d-block', 'text-start', 'mb-1');
                list.append(option);
            }
            if (!list.children.length) list.append(element('p', 'Sin subcarpetas disponibles.'));
        } catch (error) {
            if (!signal.aborted) byId('inventoryBrowserPath').textContent = error.message;
        }
    }

    selector.addEventListener('change', () => {
        if (byId('inventoryScopeTree').open) byId('inventoryScopeTree').close();
        selectScope(catalog.find(item => String(item.root_id) === selector.value));
    });
    byId('inventoryScopeMode').addEventListener('change', event => {
        if (actionPending) {
            event.target.value = source?.relative_path ? 'folder' : 'library';
            return;
        }
        if (event.target.value === 'folder') openScopeTree();
        else selectScope(catalog.find(item => item.root_id === source?.root_id));
    });
    byId('inventorySelectFolder').addEventListener('click', openScopeTree);
    byId('inventoryScopeTree').addEventListener('close', () => {
        treeController?.abort();
        byId('inventoryScopeMode').value = source?.relative_path ? 'folder' : 'library';
        restart();
    });
    byId('inventoryDescendants').addEventListener('change', event => {
        if (actionPending) {
            event.target.checked = Boolean(source?.descendants);
            return;
        }
        selectScope({ ...source, descendants: event.target.checked });
    });
    const triggers = Array.from(workspace.querySelectorAll('[data-tab]'));
    for (const trigger of triggers) {
        trigger.addEventListener('click', () => showTab(trigger.dataset.tab));
        trigger.addEventListener('keydown', event => {
            const index = triggers.indexOf(trigger);
            const next = { ArrowRight: (index + 1) % triggers.length, ArrowLeft: (index + triggers.length - 1) % triggers.length,
                Home: 0, End: triggers.length - 1 }[event.key];
            if (next === undefined) return;
            event.preventDefault();
            showTab(triggers[next].dataset.tab);
            triggers[next].focus();
        });
    }
    byId('inventoryRefresh').addEventListener('click', () => {
        coverageChanged = true;
        coverageRequestAt = 0;
        restart();
    });
    byId('inventoryShaMode').addEventListener('change', event => {
        if (source) preference('inventory-sha-mode-' + source.root_id, event.target.value);
    });
    byId('inventorySaveDiscovery').addEventListener('click', () => {
        if (!source) return;
        const { root_path: path, root_id: rootId } = source;
        perform(async () => {
            const root = catalog.find(item => item.root_id === rootId && !item.relative_path);
            await request(urls.register, { method: 'POST', timeout: 90000, body: {
                root_path: path, label: root.label, location_type: root.location_type,
                include_subfolders: byId('inventorySubfolders').checked
            } });
        }, { after: null, reselect: true });
    });
    byId('inventoryUpdateDiscovery').addEventListener('click', () => start('discovery'));
    byId('inventoryVerify').addEventListener('click', () => start('discovery', false, 'verify'));
    for (const trigger of workspace.querySelectorAll('[data-force]')) trigger.addEventListener('click', () => start(trigger.dataset.force, true));
    byId('inventoryRegister').addEventListener('submit', event => {
        event.preventDefault();
        perform(() => request(urls.register, { method: 'POST', timeout: 90000, body: {
            root_path: byId('inventoryPath').value, label: byId('inventoryLabel').value.trim() || undefined,
            include_subfolders: byId('inventoryNewSubfolders').checked
        } }), { after: 'summary', reselect: true });
    });
    byId('inventoryBrowse').addEventListener('click', () => { byId('inventoryBrowser').showModal(); browse(); });
    byId('inventoryBrowserDrives').addEventListener('click', () => browse());
    byId('inventoryBrowserUp').addEventListener('click', () => {
        const trimmed = browserPath.replace(/[\\/]+$/, '');
        const slash = Math.max(trimmed.lastIndexOf('\\'), trimmed.lastIndexOf('/'));
        if (slash < 0 || /^\\\\[^\\]+\\[^\\]+$/.test(trimmed)) browse();
        else browse(trimmed.slice(0, slash <= 2 ? slash + 1 : slash));
    });
    byId('inventoryBrowserUse').addEventListener('click', () => {
        if (browserPath) byId('inventoryPath').value = browserPath;
        byId('inventoryBrowser').close();
    });
    byId('inventoryBrowser').addEventListener('close', () => browserRequest?.abort());
    byId('inventoryJobDetail').addEventListener('close', () => detailRequest?.abort());

    async function initialCatalog() {
        const params = new URLSearchParams(location.search);
        if (!params.has('jobs_folder')) return loadCatalog();
        const key = params.get('root_id') + '|' + (params.get('relative_path') || '');
        await loadCatalog({ key, descendants: true });
        if (!source || scopeKey(source) !== key || String(source.folder_id) !== params.get('jobs_folder')
                || String(source.generation) !== params.get('generation')) {
            selectScope(null);
            tell('La carpeta del Explorador ha cambiado. Selecciona de nuevo la biblioteca y la carpeta.');
            return;
        }
        showTab('jobs');
    }

    initialCatalog().catch(error => {
        selector.replaceChildren(new Option('Bibliotecas no disponibles', ''));
        tell(error.message);
        draw();
    });
})();
