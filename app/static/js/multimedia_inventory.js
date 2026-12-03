document.addEventListener('DOMContentLoaded', function () {
    const dashboard = document.getElementById('inventoryDashboard');
    if (!dashboard) return;

    const url = {
        sources: dashboard.dataset.sourcesUrl,
        jobs: dashboard.dataset.jobsUrl,
        activity: dashboard.dataset.activityUrl,
        overview: dashboard.dataset.overviewUrl,
        files: dashboard.dataset.filesUrl,
        duplicates: dashboard.dataset.duplicatesUrl,
        visualGroups: dashboard.dataset.visualGroupsUrl,
        resume: dashboard.dataset.resumeUrl,
        inventoryStart: dashboard.dataset.inventoryStartUrl,
        visualStart: dashboard.dataset.visualStartUrl
    };
    const visualEnabled = dashboard.dataset.visualEnabled === 'true';
    const relativePathInput = document.getElementById('relativePath');
    const sourceSelector = document.getElementById('analysisSourceSelector');
    const sourceDetails = document.getElementById('analysisSourceDetails');
    const sourceEmpty = document.getElementById('analysisSourceEmpty');
    const errorBox = document.getElementById('dashboardError');
    const metadata = initMultimediaMetadata(requestJson, displayStatus);
    const savedScopeKey = 'multimedia-analysis-scope';
    let activeRoot = null;
    let activeSource = null;
    let analysisSources = [];
    let page = 1;
    let pollTimer = null;
    let polling = false;
    let pollInFlight = false;
    let lastValidPollAt = null;
    let visualJobRunning = false;

    function queryUrl(base, includePage) {
        const params = new URLSearchParams({
            root_id: String(activeRoot.id),
            path: relativePathInput.value
        });
        if (includePage) params.set('page', String(page));
        return base + '?' + params.toString();
    }

    async function requestJson(target, options) {
        let response;
        let body;
        const controller = new AbortController();
        const requestOptions = Object.assign({}, options || {}, {
            signal: controller.signal
        });
        const timeout = window.setTimeout(function () {
            controller.abort();
        }, 12000);
        try {
            response = await fetch(target, requestOptions);
            body = await response.json();
        } catch (error) {
            if (!response || error.name === 'AbortError' || error instanceof TypeError) {
                error.connectionLost = true;
            } else {
                error.responseReceived = true;
                error.status = response.status;
            }
            throw error;
        } finally {
            window.clearTimeout(timeout);
        }
        if (!response.ok) {
            const error = new Error(
                body.error || 'Flask respondió con HTTP ' + response.status + '.'
            );
            error.responseReceived = true;
            error.status = response.status;
            error.payload = body;
            throw error;
        }
        return body;
    }

    function showError(message) {
        errorBox.textContent = message;
        errorBox.classList.remove('d-none');
    }

    function clearError() {
        errorBox.textContent = '';
        errorBox.classList.add('d-none');
    }

    function showConnectionLost(error) {
        const alert = document.getElementById('workerConnectionAlert');
        const lastResponse = lastValidPollAt
            ? lastValidPollAt.toLocaleString()
            : 'ninguna respuesta válida todavía';
        const category = error && error.connectionLost
            ? 'CONNECTION LOST: no hay respuesta de Flask'
            : 'Flask respondió, pero falló la consulta de estado';
        alert.textContent = category + ' (' +
            (error && error.message ? error.message : 'error de red') +
            '). El estado real del worker es desconocido; se conserva el último ' +
            'progreso mostrado y se reintentará. ' +
            'Última respuesta válida: ' + lastResponse + '.';
        alert.classList.remove('d-none');
        document.getElementById('pollingStatus').textContent =
            'Conexión perdida · reintentando automáticamente';
        refreshIndependentActivity().catch(function (activityError) {
            alert.textContent += ' El registro independiente tampoco respondió: ' +
                activityError.message + '.';
        });
    }

    async function refreshIndependentActivity() {
        const wrappers = document.querySelectorAll(
            '[data-worker-type][data-worker-id]'
        );
        for (const wrapper of wrappers) {
            const type = wrapper.dataset.workerType;
            const id = wrapper.dataset.workerId;
            const target = url.activity.replace(
                '/inventory/0',
                '/' + type + '/' + id
            );
            const result = await requestJson(target);
            let list = wrapper.querySelector('[data-worker-activity]');
            if (!list) {
                list = document.createElement('ul');
                list.className = 'small text-muted mt-1 mb-0';
                list.dataset.workerActivity = 'true';
                wrapper.appendChild(list);
            }
            list.replaceChildren();
            result.events.slice(-5).forEach(function (event) {
                const item = document.createElement('li');
                item.textContent = new Date(event.timestamp).toLocaleString() +
                    ' · ' + event.event + ' · ' + event.phase +
                    (event.item ? ' · ' + event.item : '') +
                    (event.message ? ' · ' + event.message : '');
                list.appendChild(item);
            });
        }
    }

    function showConnectionRestored() {
        const alert = document.getElementById('workerConnectionAlert');
        alert.classList.add('d-none');
        alert.textContent = '';
        lastValidPollAt = new Date();
        document.getElementById('pollingStatus').textContent = polling
            ? 'Conectado · respuesta ' + lastValidPollAt.toLocaleTimeString()
            : 'Actualización detenida';
    }

    function displayStatus(status) {
        const labels = {
            pending: 'Pendiente',
            running: 'En ejecución',
            stopping: 'Parada solicitada',
            stopped: 'Detenido',
            completed: 'Completado',
            completed_with_errors: 'Completado con errores',
            failed: 'Error',
            error: 'Error',
            interrupted: 'Interrumpido',
            worker_lost: 'WORKER LOST',
            stalled: 'STALLED'
        };
        return labels[status] || status;
    }

    function addCell(row, value, className) {
        const cell = document.createElement('td');
        cell.textContent = value == null ? '—' : String(value);
        if (className) cell.className = className;
        row.appendChild(cell);
        return cell;
    }

    function formatBytes(value) {
        if (value == null) return '—';
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        let size = Number(value);
        let index = 0;
        while (size >= 1024 && index < units.length - 1) {
            size /= 1024;
            index += 1;
        }
        return size.toFixed(index ? 1 : 0) + ' ' + units[index];
    }

    function setAnalysisSource(source) {
        activeSource = source || null;
        activeRoot = source ? {
            id: source.root_id,
            name: source.label
        } : null;
        relativePathInput.value = source ? source.relative_path : '';
        metadata.setSource(activeSource);
        try {
            if (source) window.sessionStorage.setItem(savedScopeKey, JSON.stringify({
                root_id: source.root_id, relative_path: source.relative_path
            }));
            else window.sessionStorage.removeItem(savedScopeKey);
        } catch (_) {
            // Restricted browser sessions can use the selector without storage.
        }
        page = 1;
        document.getElementById('startInventoryBtn').disabled = !source;
        document.getElementById('refreshResultsBtn').disabled = !source;
        const visualButton = document.getElementById('startVisualBtn');
        if (visualButton) visualButton.disabled = !source || !visualEnabled;
        if (source) {
            sourceDetails.textContent = 'Carpeta activa: ' + source.label +
                ' · Ruta: ' + source.path + ' · Descubrimiento ' +
                source.status + ' · ' + source.files_found + ' archivos · ' +
                source.folders_processed + ' carpetas procesadas';
            document.getElementById('startInventoryBtn').textContent =
                'Iniciar inventario SHA-256 de ' + source.label;
            if (visualButton) {
                visualButton.textContent =
                    'Iniciar análisis visual de ' + source.label;
            }
            refreshDashboard();
        } else {
            sourceDetails.textContent =
                'Selecciona una carpeta cuyo descubrimiento haya finalizado correctamente.';
            document.getElementById('startInventoryBtn').textContent =
                'Iniciar inventario SHA-256';
            if (visualButton) {
                visualButton.textContent = 'Iniciar análisis visual';
            }
            const body = document.getElementById('jobHistory');
            body.replaceChildren();
            const row = body.insertRow();
            addCell(row, 'Selecciona una carpeta descubierta para consultar sus trabajos.', null).colSpan = 6;
            document.getElementById('activeJobProgress').replaceChildren();
            if (pollTimer) window.clearInterval(pollTimer);
            pollTimer = null;
            polling = false;
        }
    }

    async function loadSources(preserveSelection) {
        const result = await requestJson(url.sources);
        let previous = preserveSelection ? activeSource : null;
        if (preserveSelection && !previous) {
            try {
                previous = JSON.parse(window.sessionStorage.getItem(savedScopeKey));
            } catch (_) {
                previous = null;
            }
        }
        analysisSources = result.sources;
        sourceSelector.replaceChildren();
        const placeholder = document.createElement('option');
        placeholder.value = '';
        placeholder.textContent = analysisSources.length
            ? 'Selecciona una carpeta descubierta'
            : result.message;
        sourceSelector.appendChild(placeholder);
        analysisSources.forEach(function (source) {
            const option = document.createElement('option');
            option.value = String(source.folder_id);
            option.textContent = source.label + ' — ' + source.path +
                ' · ' + source.status + ' · ' + source.files_found +
                ' archivos · ' + source.folders_processed + ' carpetas';
            sourceSelector.appendChild(option);
        });
        sourceSelector.disabled = !analysisSources.length;
        sourceEmpty.classList.toggle('d-none', analysisSources.length > 0);
        const selectedSource = analysisSources.find(function (source) {
            return previous && source.root_id === previous.root_id &&
                source.relative_path === previous.relative_path;
        }) || null;
        sourceSelector.value = selectedSource
            ? String(selectedSource.folder_id)
            : '';
        setAnalysisSource(selectedSource);
    }

    async function loadJobs() {
        const result = await requestJson(queryUrl(url.jobs));
        showConnectionRestored();
        const body = document.getElementById('jobHistory');
        const progress = document.getElementById('activeJobProgress');
        body.replaceChildren();
        progress.replaceChildren();
        if (!result.jobs.length) {
            const row = body.insertRow();
            addCell(row, 'Todavía no hay trabajos para esta carpeta.', null).colSpan = 6;
        }

        let hasActiveJob = false;
        visualJobRunning = false;
        result.jobs.forEach(function (job) {
            const row = body.insertRow();
            addCell(row, job.type === 'visual' ? 'Análisis visual' : 'Inventario');
            addCell(row, displayStatus(job.status));
            addCell(row, job.percent + '% (' + job.files_processed + '/' + job.files_found + ')');
            addCell(row, job.elapsed_seconds + ' s');
            addCell(row, job.error_message || '');
            const action = row.insertCell();
            if (job.resumable) {
                const resumeButton = document.createElement('button');
                resumeButton.type = 'button';
                resumeButton.className = 'btn btn-sm btn-outline-primary';
                resumeButton.textContent = 'Reanudar';
                resumeButton.addEventListener('click', function () {
                    resumeJob(job).catch(function (error) { showError(error.message); });
                });
                action.appendChild(resumeButton);
            }
            if (job.status === 'pending' || job.status === 'running') {
                hasActiveJob = true;
                if (job.type === 'visual') visualJobRunning = true;
            }
            if ([
                'pending',
                'running',
                'worker_lost',
                'stalled',
                'error'
            ].includes(job.status)) {
                const wrapper = document.createElement('div');
                wrapper.className = 'mb-3';
                wrapper.dataset.workerType = job.type;
                wrapper.dataset.workerId = String(job.id);
                const label = document.createElement('div');
                label.className = 'd-flex justify-content-between small mb-1';
                const title = document.createElement('span');
                title.textContent = (job.type === 'visual' ? 'Análisis visual' : 'Inventario') +
                    ' · ' + displayStatus(job.status);
                const percent = document.createElement('span');
                percent.textContent = job.percent + '%';
                label.append(title, percent);
                const bar = document.createElement('div');
                bar.className = 'progress';
                bar.setAttribute('role', 'progressbar');
                bar.setAttribute('aria-valuenow', String(job.percent));
                bar.setAttribute('aria-valuemin', '0');
                bar.setAttribute('aria-valuemax', '100');
                const fill = document.createElement('div');
                fill.className = 'progress-bar';
                fill.style.width = job.percent + '%';
                bar.appendChild(fill);
                const detail = document.createElement('div');
                detail.className = 'small text-muted mt-1';
                detail.textContent = 'Fase: ' + (job.phase || 'No disponible') +
                    ' · Encontrados/seleccionados: ' + job.files_found +
                    ' · procesados: ' + job.files_processed +
                    ' · omitidos: ' + job.files_skipped +
                    ' · pendientes: ' + job.files_pending +
                    ' · errores: ' + job.files_with_errors;
                const metadata = document.createElement('div');
                metadata.className = 'small text-muted';
                metadata.textContent =
                    (job.current_item ? 'Procesando: ' + job.current_item + ' · ' : '') +
                    (job.last_completed_item
                        ? 'Último completado: ' + job.last_completed_item + ' · '
                        : '') +
                    'Worker vivo: ' + (job.worker_alive ? 'Sí' : 'No') +
                    (job.worker_pid ? ' · PID: ' + job.worker_pid : '') +
                    (job.last_activity_at
                        ? ' · Heartbeat: ' + new Date(job.last_activity_at).toLocaleString()
                        : '') +
                    (job.last_checkpoint_at
                        ? ' · Checkpoint: ' + new Date(job.last_checkpoint_at).toLocaleString()
                        : '');
                wrapper.append(label, bar, detail, metadata);
                if (job.no_progress_observed) {
                    const warning = document.createElement('div');
                    warning.className = 'small text-warning';
                    warning.textContent = 'El worker sigue vivo, pero no se observa un checkpoint reciente.';
                    wrapper.appendChild(warning);
                }
                if (job.activity && job.activity.length) {
                    const events = document.createElement('ul');
                    events.className = 'small text-muted mt-1 mb-0';
                    events.dataset.workerActivity = 'true';
                    job.activity.slice(-5).forEach(function (event) {
                        const item = document.createElement('li');
                        item.textContent = new Date(event.timestamp).toLocaleString() +
                            ' · ' + event.event + ' · ' + event.phase +
                            (event.item ? ' · ' + event.item : '') +
                            (event.message ? ' · ' + event.message : '');
                        events.appendChild(item);
                    });
                    wrapper.appendChild(events);
                }
                if (job.status === 'worker_lost' || job.status === 'stalled') {
                    const warning = document.createElement('div');
                    warning.className = 'small text-danger';
                    warning.textContent = job.status === 'worker_lost'
                        ? 'No se encuentra el worker; el progreso confirmado se conserva.'
                        : 'STALLED: el worker está vivo, pero el checkpoint no avanza.';
                    wrapper.appendChild(warning);
                }
                progress.appendChild(wrapper);
            }
        });

        document.getElementById('startInventoryBtn').disabled =
            !activeSource || hasActiveJob;
        const visualButton = document.getElementById('startVisualBtn');
        if (visualButton) {
            visualButton.disabled = !activeSource || hasActiveJob || !visualEnabled;
        }
        if (hasActiveJob && !pollTimer) startPolling();
        document.getElementById('pollingStatus').textContent = polling
            ? 'Conectado · respuesta ' + (
                lastValidPollAt
                    ? lastValidPollAt.toLocaleTimeString()
                    : 'recibida'
            )
            : 'Actualización detenida';
        if (!hasActiveJob && pollTimer) {
            window.clearInterval(pollTimer);
            pollTimer = null;
            polling = false;
            document.getElementById('pollingStatus').textContent = 'Actualización detenida';
            await refreshResults();
            window.dispatchEvent(new Event('multimedia-inventory-results-changed'));
        }
        return hasActiveJob;
    }

    async function resumeJob(job) {
        clearError();
        const base = url.resume
            .replace('/inventory/0/resume', '/' + job.type + '/' + job.id + '/resume');
        await requestJson(base, { method: 'POST' });
        startPolling();
        await loadJobs();
    }

    async function refreshOverview() {
        const summary = await requestJson(queryUrl(url.overview));
        document.querySelectorAll('[data-stat]').forEach(function (element) {
            element.textContent = summary[element.dataset.stat] ?? 0;
        });
        const typeCounts = document.getElementById('typeCounts');
        typeCounts.replaceChildren();
        Object.keys(summary.by_type).sort().forEach(function (type) {
            const badge = document.createElement('span');
            badge.className = 'badge bg-secondary';
            badge.textContent = type + ': ' + summary.by_type[type];
            typeCounts.appendChild(badge);
        });
        if (!Object.keys(summary.by_type).length) {
            typeCounts.textContent = 'Sin archivos inventariados.';
        }
        const recent = document.getElementById('recentFiles');
        recent.replaceChildren();
        summary.recent_files.forEach(function (file) {
            const row = recent.insertRow();
            addCell(row, file.filename);
            addCell(row, file.media_type);
            addCell(row, file.status);
            addCell(row, file.visual_status || 'Pendiente');
            addCell(row, formatBytes(file.size_bytes));
        });
        if (!summary.recent_files.length) {
            const row = recent.insertRow();
            addCell(row, 'Sin archivos inventariados.').colSpan = 5;
        }
    }

    async function refreshFiles() {
        const result = await requestJson(queryUrl(url.files, true) + '&per_page=50');
        const body = document.getElementById('inventoryFiles');
        body.replaceChildren();
        result.files.forEach(function (file) {
            const row = body.insertRow();
            addCell(row, file.filename);
            addCell(row, file.media_type);
            const status = file.status === 'error'
                ? (file.status + ': ' + (file.error || ''))
                : file.status;
            addCell(row, status);
            addCell(row, file.sha256 || '—');
            addCell(row, file.visual_status === 'error'
                ? 'Error: ' + (file.visual_error || '')
                : file.visual_status || 'Pendiente');
            addCell(row, file.visual_phash || '—');
            addCell(row, file.visual_dhash || '—');
        });
        if (!result.files.length) {
            const row = body.insertRow();
            addCell(row, 'Sin archivos inventariados.').colSpan = 7;
        }
        const pages = Math.max(1, Math.ceil(result.total / result.per_page));
        document.getElementById('filePageStatus').textContent =
            'Página ' + result.page + ' de ' + pages + ' · ' + result.total + ' archivos';
        document.getElementById('previousPageBtn').disabled = result.page <= 1;
        document.getElementById('nextPageBtn').disabled = result.page >= pages;
    }

    async function refreshDuplicates() {
        const result = await requestJson(queryUrl(url.duplicates));
        const container = document.getElementById('exactDuplicates');
        container.replaceChildren();
        if (!result.groups.length) {
            container.textContent = 'No se encontraron duplicados exactos.';
            return;
        }
        result.groups.forEach(function (group) {
            const item = document.createElement('div');
            item.className = 'border rounded p-2 mb-2';
            const heading = document.createElement('strong');
            heading.textContent = group.file_count + ' archivos · SHA-256 ' + group.sha256;
            const names = document.createElement('div');
            names.className = 'small text-muted';
            names.textContent = group.files.map(function (file) {
                return file.filename;
            }).join(' · ');
            item.append(heading, names);
            container.appendChild(item);
        });
    }

    async function refreshVisualGroups() {
        if (!visualEnabled) return;
        const target = new URL(queryUrl(url.visualGroups), window.location.origin);
        target.searchParams.set('level', document.getElementById('similarityLevel').value);
        const result = await requestJson(target.toString());
        const container = document.getElementById('visualGroups');
        container.replaceChildren();
        if (!result.groups.length) {
            container.textContent = 'No hay grupos visuales para este umbral.';
            return;
        }
        result.groups.forEach(function (group) {
            const item = document.createElement('div');
            item.className = 'border rounded p-2 mb-2';
            const heading = document.createElement('strong');
            heading.textContent = (group.kind === 'visual_duplicate' ? 'Duplicados visuales' : 'Similares') +
                ' · ' + group.level + ' · ' + group.file_count + ' archivos';
            const distances = document.createElement('div');
            distances.className = 'small text-muted';
            distances.textContent = 'Distancia máxima: pHash ' + group.max_phash_distance +
                ' / dHash ' + group.max_dhash_distance;
            const names = document.createElement('div');
            names.textContent = group.files.map(function (file) {
                return file.filename;
            }).join(' · ');
            item.append(heading, distances, names);
            container.appendChild(item);
        });
    }

    async function refreshResults() {
        if (!activeRoot) return;
        await Promise.all([
            refreshOverview(),
            refreshFiles(),
            refreshDuplicates(),
            refreshVisualGroups()
        ]);
    }

    async function refreshDashboard() {
        if (!activeRoot) return;
        clearError();
        try {
            await Promise.all([loadJobs(), refreshResults()]);
        } catch (error) {
            showError(error.message);
        }
    }

    async function startJob(type) {
        if (!activeRoot || !activeSource) return;
        clearError();
        const isVisual = type === 'visual';
        const payload = {
            root_id: activeRoot.id,
            relative_path: relativePathInput.value,
            generation: activeSource.generation
        };
        if (isVisual) payload.force_reanalysis = document.getElementById('forceVisual').checked;
        else payload.force_rehash = document.getElementById('forceRehash').checked;
        try {
            await requestJson(isVisual ? url.visualStart : url.inventoryStart, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });
            startPolling();
            await loadJobs();
        } catch (error) {
            showError(error.message);
        }
    }

    function startPolling() {
        if (pollTimer) window.clearInterval(pollTimer);
        polling = true;
        pollTimer = window.setInterval(async function () {
            if (pollInFlight) return;
            pollInFlight = true;
            try {
                const active = await loadJobs();
                if (active) {
                    await Promise.all([refreshOverview(), refreshFiles()]);
                    if (visualJobRunning) await refreshVisualGroups();
                }
            } catch (error) {
                showConnectionLost(error);
            } finally {
                pollInFlight = false;
            }
        }, 3000);
    }

    sourceSelector.addEventListener('change', function () {
        document.getElementById('forceRehash').checked = false;
        const source = analysisSources.find(function (item) {
            return String(item.folder_id) === sourceSelector.value;
        });
        setAnalysisSource(source || null);
    });
    window.addEventListener('multimedia-discovery-sources-changed', function () {
        loadSources(true).catch(function (error) { showError(error.message); });
    });
    window.addEventListener('multimedia-analysis-source-select', function (event) {
        const detail = event.detail || {};
        if (detail.folder_id == null) {
            sourceSelector.value = '';
            setAnalysisSource(null);
            showError(detail.message || 'El descubrimiento no es válido para análisis.');
            return;
        }
        const source = analysisSources.find(function (item) {
            return item.folder_id === detail.folder_id;
        });
        if (!source) {
            loadSources(false).then(function () {
                selectAnalysisSource(detail.folder_id, detail.force_rehash);
            }).catch(function (error) {
                showError(error.message);
            });
            return;
        }
        selectAnalysisSource(detail.folder_id, detail.force_rehash);
    });

    function selectAnalysisSource(folderId, forceRehash) {
        const source = analysisSources.find(function (item) {
            return item.folder_id === folderId;
        });
        if (!source) {
            sourceSelector.value = '';
            setAnalysisSource(null);
            showError('La carpeta no forma parte de un descubrimiento completado y válido.');
            return;
        }
        sourceSelector.value = String(source.folder_id);
        if (typeof forceRehash === 'boolean') {
            document.getElementById('forceRehash').checked = forceRehash;
        }
        clearError();
        setAnalysisSource(source);
    }

    document.getElementById('startInventoryBtn').addEventListener('click', function () {
        startJob('inventory');
    });
    const visualButton = document.getElementById('startVisualBtn');
    if (visualButton) visualButton.addEventListener('click', function () { startJob('visual'); });
    document.getElementById('refreshResultsBtn').addEventListener('click', function () {
        refreshResults().catch(function (error) { showError(error.message); });
    });
    document.getElementById('similarityLevel')?.addEventListener('change', function () {
        refreshVisualGroups().catch(function (error) { showError(error.message); });
    });
    document.getElementById('previousPageBtn').addEventListener('click', function () {
        page = Math.max(1, page - 1);
        refreshFiles().catch(function (error) { showError(error.message); });
    });
    document.getElementById('nextPageBtn').addEventListener('click', function () {
        page += 1;
        refreshFiles().catch(function (error) { showError(error.message); });
    });

    loadSources(true).catch(function (error) {
        sourceSelector.disabled = true;
        sourceEmpty.classList.remove('d-none');
        sourceEmpty.textContent = error.message;
        showError(error.message);
    });
});
