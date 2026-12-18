function initMultimediaMetadata(requestJson, displayStatus, coverageTimeout) {
    const element = (id) => document.getElementById('metadata' + id);
    const panel = element('Panel');
    const states = {
        current: 'Vigente', pending: 'Pendiente', outdated: 'Desactualizado',
        no_metadata: 'Sin metadatos relevantes', error: 'Error'
    };
    const reasons = {
        overlapping_operation: 'Hay otro trabajo multimedia activo en este ámbito.',
        active_manifest_unavailable: 'La generación activa cambió o dejó de estar disponible.',
        source_unavailable: 'La carpeta o unidad no está disponible.',
        invalid_metadata_scope: 'La carpeta seleccionada no está disponible para este trabajo.',
        requested_stop: 'Parada solicitada.',
        file_errors: 'Algunos archivos requieren revisión.',
        worker_lost: 'Se confirmó la salida del worker.',
        worker_start_failed: 'No se pudo iniciar el worker.',
        exiftool_unavailable: 'ExifTool no está disponible.',
        child_containment_unavailable: 'No se pudo asegurar la contención del proceso ExifTool.',
        job_not_resumable: 'Este trabajo no se puede reanudar.',
        file_extraction_error: 'ExifTool no pudo extraer los metadatos.',
        file_unavailable: 'No se pudo acceder al archivo.',
        manifest_changed: 'El archivo cambió desde el descubrimiento.',
        file_changed_during_extraction: 'El archivo cambió durante la extracción.',
        timeout: 'Tiempo de extracción agotado.',
        batch_timeout: 'Tiempo de reintento del lote agotado.',
        output_limit: 'La respuesta superó el límite de tamaño.',
        invalid_json: 'ExifTool devolvió una respuesta inválida.',
        unmatched_response: 'No se pudo asociar la respuesta al archivo.',
        extraction_failed: 'La extracción se interrumpió por un error.'
    };
    let source = null;
    let revision = 0;
    let overview = null;
    let job = null;
    let busy = false;
    let timer = null;
    let failures = 0;
    let needsOverview = false;
    let sourceChanged = false;
    let lastResponse = null;
    let page = 1;
    let nextError = null;

    const byId = (url, id) => url.replace(/\/0(?=\/|$)/, '/' + id);
    const active = (value) => value && ['pending', 'running', 'stopping'].includes(value.status);
    const dateText = (value) => value ? new Date(value).toLocaleString() : '—';
    const reasonText = (code) => reasons[code] || 'Incidencia del trabajo (' + code + ').';
    const scopeKey = (value) => value && [value.root_id, value.generation, value.folder_id].join(':');

    function schedule(delay) {
        window.clearTimeout(timer);
        timer = null;
        if (source && !busy && !sourceChanged &&
            (needsOverview || active(job) || overview?.blocker || failures)) {
            timer = window.setTimeout(() => refresh(), delay);
        }
    }

    function paintControls() {
        const blocked = busy || failures > 0 || sourceChanged || !overview || !overview.exiftool_available;
        element('Start').disabled = Boolean(blocked || !overview.total || overview.blocker || active(job));
        element('Resume').disabled = Boolean(blocked || overview.blocker || !job?.resumable);
        element('Stop').disabled = busy || failures > 0 || !job?.stoppable || job.status === 'stopping';
        element('Force').disabled = element('Start').disabled;
        element('Errors').disabled = busy || failures > 0 || !job?.files_errors;
        element('Previous').disabled = busy || !overview || page <= 1;
        element('Next').disabled = busy || !overview || page >= overview.pages;
        element('Refresh').disabled = busy || sourceChanged;
    }

    function paintOverview(data) {
        page = data.page;
        const values = [
            ['Generación', data.generation], ['Archivos multimedia', data.total],
            ['Vigentes', data.counts.current], ['Pendientes', data.counts.pending],
            ['Desactualizados', data.counts.outdated], ['Sin metadatos relevantes', data.counts.no_metadata],
            ['Errores', data.counts.error], ['Cobertura (vigentes y sin metadatos)', data.coverage_percent + ' %'],
            ['Último registro de extracción', dateText(data.last_extraction_at)],
            ['ExifTool', data.exiftool_available ? 'Ejecutable disponible' : 'Ejecutable no disponible']
        ];
        element('Coverage').replaceChildren();
        for (const [label, value] of values) {
            const term = document.createElement('dt');
            term.className = 'col-sm-6';
            term.textContent = label;
            const definition = document.createElement('dd');
            definition.className = 'col-sm-6';
            definition.textContent = value;
            element('Coverage').append(term, definition);
        }
        element('Blocker').textContent = data.blocker?.message || '';
        element('Blocker').hidden = !data.blocker;
        element('Files').replaceChildren();
        for (const file of data.files) {
            const row = element('Files').insertRow();
            const link = document.createElement('a');
            link.href = byId(panel.dataset.detailUrl, file.id);
            link.textContent = file.relative_path || file.name;
            row.insertCell().appendChild(link);
            row.insertCell().textContent = states[file.status] || file.status;
        }
        if (!data.files.length) {
            const cell = element('Files').insertRow().insertCell();
            cell.colSpan = 2;
            cell.textContent = 'Sin archivos multimedia en el manifiesto.';
        }
        element('Page').textContent = 'Página ' + page + ' de ' + data.pages;
        element('Results').hidden = false;
    }

    function paintJob(next) {
        if (next?.id !== job?.id || !next?.files_errors) {
            element('ErrorList').hidden = true;
            nextError = null;
        }
        job = next;
        lastResponse = new Date();
        element('Progress').hidden = !job;
        if (!job) return;
        const observed = {
            stalled: 'heartbeat vencido · proceso vivo',
            worker_lost: 'worker no disponible',
            identity_unverified: 'identidad del worker sin verificar'
        }[job.worker_state];
        const process = observed || (job.worker_alive ? 'worker vivo' : '');
        element('JobStatus').textContent = 'Trabajo #' + job.id + ' · ' + displayStatus(job.status) +
            (process ? ' · ' + process : '') + (job.force ? ' · extracción forzada' : '');
        const percent = Math.max(0, Math.min(100, Number(job.percent) || 0));
        element('ProgressFill').style.width = percent + '%';
        element('ProgressBar').setAttribute('aria-valuenow', String(percent));
        element('JobCounts').textContent =
            job.files_processed + '/' + job.files_total + ' procesados (' + percent + ' %) · ' +
            job.files_extracted + ' extraídos · ' + job.files_reused + ' reutilizados · ' +
            job.files_without_metadata + ' sin metadatos · ' + job.files_errors + ' errores · ' +
            job.warnings + ' advertencias';
        element('JobDetails').textContent = [
            job.current_folder ? 'Carpeta ' + job.current_folder : null,
            job.current_batch ? 'Lote ' + job.current_batch : null,
            job.last_confirmed_batch != null ? 'Último lote confirmado ' + job.last_confirmed_batch : null,
            'Tiempo ' + job.elapsed_seconds + ' s',
            job.files_per_second != null ? job.files_per_second + ' archivos/s' : null,
            job.eta_seconds != null ? 'Restan aprox. ' + job.eta_seconds + ' s' : null,
            'Último heartbeat ' + dateText(job.heartbeat_at),
            job.reason ? reasonText(job.reason) : null,
            job.diagnostic ? [
                job.diagnostic.phase, job.diagnostic.exception, job.diagnostic.message,
                job.diagnostic.sqlite_name, job.diagnostic.file_id ? 'Archivo #' + job.diagnostic.file_id : null
            ].filter(Boolean).join(' · ') : null
        ].filter(Boolean).join(' · ');
    }

    async function perform(task, onSuccess, onFailure) {
        if (busy || !source || sourceChanged) return;
        const current = revision;
        busy = true;
        window.clearTimeout(timer);
        paintControls();
        try {
            const result = await task();
            if (current === revision) {
                failures = 0;
                element('Connection').hidden = true;
                onSuccess(result);
            }
        } catch (error) {
            if (current === revision) onFailure(error);
        } finally {
            busy = false;
            paintControls();
            const delay = failures ? Math.min(24000, 3000 * 2 ** (failures - 1)) : 3000;
            schedule(current !== revision ? 0 : delay);
        }
    }

    function showConnectionIssue(error) {
        failures += 1;
        const message = error.connectionLost
            ? 'Se perdió la comunicación HTTP.'
            : 'No se pudo actualizar el seguimiento (HTTP).';
        element('Connection').textContent = message + (lastResponse
            ? ' Se conserva el último estado conocido, de las ' + lastResponse.toLocaleTimeString() + '.'
            : ' Aún no hay progreso confirmado en esta vista.') + ' Se reintentará la consulta.';
        element('Connection').hidden = false;
    }

    function refresh() {
        const loadingScope = needsOverview || !active(job);
        const params = new URLSearchParams({
            root_id: source.root_id, generation: source.generation, folder_id: source.folder_id,
            path: source.relative_path, page: page
        });
        const target = loadingScope ? panel.dataset.overviewUrl + '?' + params
            : byId(panel.dataset.jobUrl, job.id);
        return perform(() => requestJson(target, loadingScope ? { timeoutMs: coverageTimeout } : undefined), (data) => {
            if (loadingScope) {
                overview = data;
                needsOverview = false;
                paintOverview(data);
            } else if (active(job) && !active(data.job)) {
                needsOverview = true;
            }
            paintJob(data.job);
        }, (error) => {
            if (loadingScope && error.status === 409) {
                sourceChanged = true;
                element('ActionError').textContent = reasonText('active_manifest_unavailable');
                element('ActionError').hidden = false;
                element('Connection').hidden = true;
            } else if (!loadingScope && error.status === 404) {
                needsOverview = true;
            } else {
                showConnectionIssue(error);
            }
        });
    }

    function navigate(pageNumber) {
        if (!busy) {
            page = pageNumber;
            needsOverview = true;
            schedule(0);
        }
    }

    function action(target, options) {
        element('ActionError').hidden = true;
        return perform(() => requestJson(target, options), (data) => {
            paintJob(data.job);
            needsOverview = true;
        }, (error) => {
            needsOverview = true;
            if (error.connectionLost || !error.status || error.status >= 500) showConnectionIssue(error);
            element('ActionError').textContent = error.payload?.blocker?.message ||
                (error.payload?.error ? reasonText(error.payload.error) :
                    'No se pudo confirmar la operación. Se volverá a consultar el estado.');
            element('ActionError').hidden = false;
        });
    }

    function loadErrors(after) {
        const params = new URLSearchParams({ after: after });
        return perform(() => requestJson(byId(panel.dataset.errorsUrl, job.id) + '?' + params), (data) => {
            const list = element('ErrorItems');
            if (after === 0) list.replaceChildren();
            for (const item of data.errors) {
                const row = document.createElement('li');
                const link = document.createElement('a');
                link.href = byId(panel.dataset.detailUrl, item.file_id);
                link.textContent = 'Archivo #' + item.file_id;
                row.append(link, ' · ' + reasonText(item.code));
                list.appendChild(row);
            }
            nextError = data.next_after;
            element('MoreErrors').hidden = nextError == null;
            element('ErrorList').hidden = false;
        }, showConnectionIssue);
    }

    function start(force) {
        if (!source || busy) return;
        if (force && !window.confirm('¿Volver a extraer los metadatos de todos los archivos del alcance seleccionado?')) return;
        element('Force').checked = false;
        action(panel.dataset.startUrl, {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                root_id: source.root_id, generation: source.generation,
                relative_path: source.relative_path, force: force
            })
        });
    }
    element('Start').addEventListener('click', () => start(element('Force').checked));
    element('Stop').addEventListener('click', () => action(byId(panel.dataset.stopUrl, job.id), { method: 'POST' }));
    element('Resume').addEventListener('click', () => action(byId(panel.dataset.resumeUrl, job.id), { method: 'POST' }));
    element('Errors').addEventListener('click', () => loadErrors(0));
    element('MoreErrors').addEventListener('click', () => { if (nextError != null) loadErrors(nextError); });
    element('Previous').addEventListener('click', () => navigate(page - 1));
    element('Next').addEventListener('click', () => navigate(page + 1));
    element('Refresh').addEventListener('click', () => navigate(page));

    return {
        startNormal() {
            start(false);
        },
        setSource(next) {
            if (scopeKey(next) === scopeKey(source)) return;
            revision += 1;
            source = next;
            overview = job = lastResponse = null;
            page = 1;
            failures = 0;
            needsOverview = Boolean(next);
            sourceChanged = false;
            element('Progress').hidden = element('Results').hidden = true;
            element('ErrorList').hidden = element('Connection').hidden = element('ActionError').hidden = true;
            element('Force').checked = false;
            element('Selection').textContent = next ? next.label : 'Selecciona una carpeta en Análisis.';
            paintControls();
            schedule(0);
        }
    };
}
