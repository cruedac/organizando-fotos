document.addEventListener('DOMContentLoaded', function () {
    const panel = document.getElementById('folderDiscovery');
    if (!panel) return;

    const urls = {
        roots: panel.dataset.rootsUrl,
        register: panel.dataset.registerUrl,
        start: panel.dataset.jobsUrl,
        job: panel.dataset.jobUrl,
        jobDetail: panel.dataset.jobDetailUrl,
        activity: panel.dataset.activityUrl,
        resume: panel.dataset.resumeUrl,
        stop: panel.dataset.stopUrl,
        reset: panel.dataset.resetUrl,
        drives: panel.dataset.drivesUrl,
        directories: panel.dataset.directoriesUrl,
        selectFolder: panel.dataset.selectFolderUrl
    };
    const pathInput = document.getElementById('discoveryFolderPath');
    const labelInput = document.getElementById('discoveryRootLabel');
    const includeSubfoldersInput = document.getElementById('includeDiscoverySubfolders');
    const rootsTable = document.getElementById('discoveryRoots');
    const statusBox = document.getElementById('discoveryStatus');
    const startButton = document.getElementById('startDiscoveryBtn');
    const registerButton = document.getElementById('registerDiscoveryRootBtn');
    const stopButton = document.getElementById('stopDiscoveryBtn');
    const resumeButton = document.getElementById('resumeDiscoveryBtn');
    const resetButton = document.getElementById('resetInventoryBtn');
    const browserModal = new bootstrap.Modal(
        document.getElementById('discoveryFolderBrowserModal')
    );
    const driveList = document.getElementById('folderBrowserDriveList');
    const directoryList = document.getElementById('folderBrowserDirectoryList');
    const currentPathLabel = document.getElementById('folderBrowserCurrentPath');
    const parentButton = document.getElementById('folderBrowserParentBtn');
    const selectBrowserFolderButton = document.getElementById(
        'selectCurrentBrowserFolderBtn'
    );
    let roots = [];
    let selectedRootId = null;
    let currentBrowserPath = '';
    let pollTimer = null;
    let activeJobRunning = false;
    let activeJobId = null;
    let stopInProgress = false;
    let registerInProgress = false;
    let registrationDirty = false;
    let lastNotifiedDiscoveryState = '';
    let lastValidJobResponseAt = null;
    let pollInFlight = false;

    async function requestJson(target, options) {
        let response;
        const controller = new AbortController();
        const requestOptions = Object.assign({}, options || {}, {
            signal: controller.signal
        });
        const timeout = window.setTimeout(function () {
            controller.abort();
        }, 12000);
        try {
            response = await fetch(target, requestOptions);
        } catch (error) {
            error.connectionLost = true;
            throw error;
        } finally {
            window.clearTimeout(timeout);
        }
        let body;
        try {
            body = await response.json();
        } catch (error) {
            error.responseReceived = true;
            throw error;
        }
        if (!response.ok) {
            const error = new Error(
                body.error || 'Flask respondió con HTTP ' + response.status + '.'
            );
            error.responseReceived = true;
            throw error;
        }
        return body;
    }

    function jobUrl(base, jobId) {
        return base.replace('/0', '/' + jobId);
    }

    function setSelectedRoot(root, relativePath) {
        selectedRootId = root ? root.id : null;
        registrationDirty = false;
        startButton.disabled = true;
        if (root) {
            pathInput.value = relativePath
                ? joinPath(root.path, relativePath)
                : root.path;
            labelInput.value = root.label;
            includeSubfoldersInput.checked = root.include_subfolders;
        }
    }

    function clearSelectedJob(message) {
        activeJobId = null;
        activeJobRunning = false;
        if (pollTimer) window.clearInterval(pollTimer);
        pollTimer = null;
        statusBox.textContent = message;
        stopButton.disabled = true;
        resumeButton.disabled = true;
    }

    async function selectRegisteredRoot(root, relativePath, allowDiscovery) {
        setSelectedRoot(root, relativePath);
        if (!allowDiscovery) {
            selectedRootId = null;
            labelInput.value = '';
            includeSubfoldersInput.checked = true;
        }
        if (root.latest_job_id) {
            await loadJob(root.latest_job_id);
        } else {
            clearSelectedJob(
                'Todavía no hay un descubrimiento para esta carpeta.'
            );
            startButton.disabled = !allowDiscovery;
        }
        if (!allowDiscovery) startButton.disabled = true;
    }

    async function selectRootForAnalysis(root) {
        await selectRegisteredRoot(root, '', true);
        const result = await requestJson(
            panel.dataset.analysisSourcesUrl
        );
        const source = result.sources.find(function (item) {
            return item.root_id === root.id && item.relative_path === '';
        });
        window.dispatchEvent(new CustomEvent(
            'multimedia-analysis-source-select',
            {
                detail: source
                    ? { folder_id: source.folder_id }
                    : {
                        message: 'El descubrimiento de «' + root.label +
                            '» no está completado y validado. No se puede ' +
                            'usar como origen de análisis.'
                    }
            }
        ));
    }

    function addActionButton(cell, text, callback) {
        const button = document.createElement('button');
        button.type = 'button';
        button.className = 'btn btn-sm btn-outline-primary me-1';
        button.textContent = text;
        button.addEventListener('click', callback);
        cell.appendChild(button);
        return button;
    }

    function statusLabel(status) {
        const labels = {
            unknown: 'Sin comprobar',
            checking: 'Comprobando',
            available: 'Disponible',
            unavailable: 'No disponible',
            pending: 'Pendiente',
            running: 'En curso',
            stopping: 'Deteniéndose',
            completed: 'Completado',
            completed_with_errors: 'Completado con errores',
            stopped: 'Detenido',
            cancelled: 'Cancelado',
            interrupted: 'Interrumpido',
            failed: 'Fallido',
            error: 'Error',
            worker_lost: 'Worker desconectado',
            blocked: 'Bloqueado',
            stalled: 'Sin progreso'
        };
        return labels[status] || status || '—';
    }

    function statusClass(status) {
        if (status === 'available' || status === 'completed') {
            return 'text-success';
        }
        if (status === 'checking' || status === 'pending' ||
                status === 'running' || status === 'stopping') {
            return 'text-warning';
        }
        if (status === 'completed_with_errors') return 'text-warning';
        if (status === 'unavailable' || status === 'failed' ||
                status === 'error' || status === 'worker_lost' ||
                status === 'blocked' || status === 'stalled') {
            return 'text-danger';
        }
        return 'text-secondary';
    }

    function appendStatus(cell, status) {
        const label = document.createElement('span');
        label.className = 'fw-semibold ' + statusClass(status);
        label.textContent = statusLabel(status);
        cell.appendChild(label);
    }

    function renderRoots() {
        rootsTable.replaceChildren();
        if (!roots.length) {
            const row = rootsTable.insertRow();
            const cell = row.insertCell();
            cell.colSpan = 9;
            cell.className = 'text-muted';
            cell.textContent = 'Todavía no hay carpetas registradas.';
            return;
        }
        roots.forEach(function (root) {
            const row = rootsTable.insertRow();
            row.insertCell().textContent = root.label;
            row.insertCell().textContent = root.path;
            row.insertCell().textContent = root.include_subfolders ? 'Sí' : 'No';
            const latestJob = root.jobs && root.jobs.length
                ? root.jobs[0]
                : null;
            appendStatus(
                row.insertCell(),
                latestJob ? latestJob.status : 'unknown'
            );
            appendStatus(row.insertCell(), root.availability_status);
            row.insertCell().textContent = String(root.folder_count);
            row.insertCell().textContent = latestJob
                ? String(latestJob.files_found)
                : '—';
            row.insertCell().textContent = root.last_checked_at
                ? new Date(root.last_checked_at).toLocaleString()
                : '—';
            const actions = row.insertCell();
            addActionButton(actions, 'Seleccionar', function () {
                selectRootForAnalysis(root).catch(showError);
            });
            const jobs = root.jobs && root.jobs.length
                ? root.jobs
                : (root.latest_job_id ? [{ id: root.latest_job_id }] : []);
            jobs.forEach(function (job) {
                const button = addActionButton(
                    actions,
                    'Ver #' + job.id,
                    function () {
                        window.location.assign(jobUrl(urls.jobDetail, job.id));
                    }
                );
                button.title = 'Abrir el detalle del trabajo de descubrimiento #' +
                    job.id + (job.status
                        ? ' (' + statusLabel(job.status) + ')'
                        : '');
                button.setAttribute(
                    'aria-label',
                    'Ver detalle del descubrimiento #' + job.id
                );
            });
        });
    }

    function showError(error) {
        statusBox.replaceChildren();
        const message = document.createElement('div');
        message.className = 'alert alert-danger mb-0';
        message.textContent = error.message || String(error);
        statusBox.appendChild(message);
    }

    function showConnectionError(error) {
        const alert = document.getElementById('discoveryConnectionAlert');
        const category = error && error.connectionLost
            ? 'CONNECTION LOST: no hay respuesta de Flask'
            : 'Flask respondió, pero falló la consulta de estado';
        alert.textContent = category + ' (' +
            (error && error.message ? error.message : 'error de red') +
            '). El estado real del worker es desconocido; se conserva el último ' +
            'progreso y se reintentará. Última ' +
            'respuesta válida: ' +
            (lastValidJobResponseAt
                ? lastValidJobResponseAt.toLocaleString()
                : 'ninguna todavía') + '.';
        alert.classList.remove('d-none');
        if (activeJobId) {
            const target = urls.activity.replace(
                '/discovery/0',
                '/discovery/' + activeJobId
            );
            requestJson(target).then(function (result) {
                const list = statusBox.querySelector('[data-worker-activity]');
                if (!list) return;
                list.replaceChildren();
                result.events.slice(-5).forEach(function (event) {
                    const item = document.createElement('li');
                    item.textContent = new Date(event.timestamp).toLocaleString() +
                        ' · ' + event.event + ' · ' + event.phase +
                        (event.item ? ' · ' + event.item : '') +
                        (event.message ? ' · ' + event.message : '');
                    list.appendChild(item);
                });
            }).catch(function (activityError) {
                alert.textContent += ' El registro independiente tampoco respondió: ' +
                    activityError.message + '.';
            });
        }
    }

    function clearConnectionError() {
        const alert = document.getElementById('discoveryConnectionAlert');
        alert.classList.add('d-none');
        alert.textContent = '';
    }

    function discoveryStatusLabel(status) {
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
            blocked: 'Worker vivo sin heartbeat reciente',
            stalled: 'STALLED'
        };
        return labels[status] || status;
    }

    function showJob(job) {
        activeJobId = job.id;
        activeJobRunning = [
            'pending',
            'running',
            'blocked',
            'stalled',
            'stopping'
        ].includes(job.status);
        statusBox.replaceChildren();
        const title = document.createElement('div');
        title.className = 'd-flex justify-content-between small mb-1';
        const detail = document.createElement('span');
        detail.textContent = (job.root_label || 'Carpeta') + ' · ' +
            discoveryStatusLabel(job.status) + ' · carpetas ' +
            job.folders_processed + '/' + job.folders_total +
            ' · archivos ' + job.files_found +
            ' · errores ' + job.folders_with_errors;
        const percent = document.createElement('span');
        percent.textContent = job.percent + '%';
        title.append(detail, percent);

        const progress = document.createElement('div');
        progress.className = 'progress';
        progress.setAttribute('role', 'progressbar');
        progress.setAttribute('aria-valuenow', String(job.percent));
        progress.setAttribute('aria-valuemin', '0');
        progress.setAttribute('aria-valuemax', '100');
        const fill = document.createElement('div');
        fill.className = 'progress-bar';
        fill.style.width = job.percent + '%';
        progress.appendChild(fill);
        statusBox.append(title, progress);

        const workerInfo = document.createElement('div');
        workerInfo.className = 'small text-muted mt-1';
        workerInfo.textContent = 'Ruta: ' + (job.root_path || 'No disponible') +
            ' · Fase: ' + (job.phase || 'No disponible') +
            (job.current_item ? ' · Procesando: ' + job.current_item : '') +
            (job.last_completed_item
                ? ' · Último checkpoint: ' + job.last_completed_item
                : '') +
            ' · Worker: ' + (
                job.worker_alive === true
                    ? 'vivo'
                    : job.worker_alive === false
                        ? 'no detectado'
                        : 'estado desconocido'
            ) +
            (job.worker_pid ? ' · PID: ' + job.worker_pid : '') +
            (job.heartbeat_at
                ? ' · Heartbeat: ' + new Date(job.heartbeat_at).toLocaleString()
                : '') +
            (job.checkpoint_at
                ? ' · Checkpoint: ' + new Date(job.checkpoint_at).toLocaleString()
                : '');
        statusBox.appendChild(workerInfo);
        if (job.no_progress_observed) {
            const warning = document.createElement('div');
            warning.className = 'small text-warning mt-1';
            warning.textContent =
                'El worker sigue vivo, pero no se observa un checkpoint reciente.';
            statusBox.appendChild(warning);
        }

        if (job.last_folder) {
            const lastFolder = document.createElement('div');
            lastFolder.className = 'small text-muted mt-1';
            lastFolder.textContent = 'Última carpeta: ' + job.last_folder;
            statusBox.appendChild(lastFolder);
        }
        if (job.updated_at) {
            const updated = document.createElement('div');
            updated.className = 'small text-muted';
            updated.textContent = 'Última actualización: ' +
                new Date(job.updated_at).toLocaleString();
            statusBox.appendChild(updated);
        }
        if (job.error_message) {
            const error = document.createElement('div');
            error.className = 'small text-warning mt-1';
            error.textContent = job.error_message;
            statusBox.appendChild(error);
        }
        if (job.folder_errors && job.folder_errors.length) {
            const errors = document.createElement('ul');
            errors.className = 'small text-warning mt-2 mb-0';
            job.folder_errors.forEach(function (folderError) {
                const item = document.createElement('li');
                item.textContent = (folderError.relative_path || '.') + ' · ' +
                    folderError.status + ' · ' + (folderError.error || 'Error de acceso');
                errors.appendChild(item);
            });
            statusBox.appendChild(errors);
        }
        const activity = document.createElement('ul');
        activity.className = 'small text-muted mt-2 mb-0';
        activity.dataset.workerActivity = 'true';
        if (job.activity && job.activity.length) {
            job.activity.slice(-5).forEach(function (event) {
                const item = document.createElement('li');
                item.textContent = new Date(event.timestamp).toLocaleString() +
                    ' · ' + event.event + ' · ' + event.phase +
                    (event.item ? ' · ' + event.item : '') +
                    (event.message ? ' · ' + event.message : '');
                activity.appendChild(item);
            });
        } else {
            const empty = document.createElement('li');
            empty.textContent = 'Sin actividad registrada.';
            activity.appendChild(empty);
        }
        statusBox.appendChild(activity);
        startButton.disabled = activeJobRunning || !selectedRootId ||
            registrationDirty;
        stopButton.disabled = !job.stoppable || stopInProgress;
        resumeButton.disabled = !job.resumable || job.worker_alive === true;
        if (activeJobRunning) {
            if (pollTimer) window.clearInterval(pollTimer);
            pollTimer = window.setInterval(function () {
                if (pollInFlight) return;
                pollInFlight = true;
                loadJob(job.id).catch(showConnectionError).finally(function () {
                    pollInFlight = false;
                });
            }, 3000);
        } else if (pollTimer) {
            window.clearInterval(pollTimer);
            pollTimer = null;
        }
    }

    async function loadJob(jobId) {
        const result = await requestJson(jobUrl(urls.job, jobId));
        lastValidJobResponseAt = new Date();
        clearConnectionError();
        showJob(result.job);
        const discoveryState = [
            result.job.id,
            result.job.generation,
            result.job.status
        ].join(':');
        if (discoveryState !== lastNotifiedDiscoveryState) {
            lastNotifiedDiscoveryState = discoveryState;
            window.dispatchEvent(new CustomEvent(
                'multimedia-discovery-sources-changed'
            ));
        }
        const rootsResult = await requestJson(urls.roots);
        roots = rootsResult.roots;
        renderRoots();
    }

    async function loadRoots() {
        const result = await requestJson(urls.roots);
        roots = result.roots;
        renderRoots();
        if (roots.length) {
            const current = roots.find(function (root) {
                return root.id === selectedRootId;
            });
            await selectRegisteredRoot(current || roots[0], '', true);
        } else {
            selectedRootId = null;
            startButton.disabled = true;
        }
    }

    function joinPath(base, relative) {
        return base.replace(/[\\/]+$/, '') + '\\' +
            relative.replace(/[\\/]+/g, '\\');
    }

    function parentPath(path) {
        const trimmed = path.replace(/[\\/]+$/, '');
        if (/^[A-Za-z]:$/.test(trimmed) || /^\\\\[^\\]+\\[^\\]+$/.test(trimmed)) {
            return '';
        }
        const separator = Math.max(trimmed.lastIndexOf('\\'), trimmed.lastIndexOf('/'));
        if (separator < 0) return '';
        if (separator === 0) return trimmed.slice(0, 1);
        if (separator === 2 && /^[A-Za-z]:/.test(trimmed)) return trimmed.slice(0, 3);
        return trimmed.slice(0, separator);
    }

    function renderDirectories(directories) {
        directoryList.replaceChildren();
        if (!directories.length) {
            const empty = document.createElement('div');
            empty.className = 'list-group-item text-muted';
            empty.textContent = 'No hay subcarpetas disponibles.';
            directoryList.appendChild(empty);
            return;
        }
        directories.forEach(function (directory) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'list-group-item list-group-item-action';
            button.textContent = '📁 ' + directory.name;
            button.addEventListener('click', function () {
                browseDirectory(directory.path).catch(showError);
            });
            directoryList.appendChild(button);
        });
    }

    async function browseDirectory(path) {
        const result = await requestJson(
            urls.directories + '?' + new URLSearchParams({ path: path })
        );
        currentBrowserPath = result.path;
        currentPathLabel.textContent = currentBrowserPath;
        driveList.replaceChildren();
        renderDirectories(result.directories || []);
        parentButton.disabled = !parentPath(currentBrowserPath);
        selectBrowserFolderButton.disabled = false;
    }

    async function openFolderBrowser() {
        currentBrowserPath = '';
        currentPathLabel.textContent = 'Unidades disponibles';
        directoryList.replaceChildren();
        selectBrowserFolderButton.disabled = true;
        parentButton.disabled = true;
        const result = await requestJson(urls.drives);
        driveList.replaceChildren();
        result.drives.forEach(function (drive) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'list-group-item list-group-item-action';
            button.textContent = drive.name + ' · ' + drive.type;
            button.addEventListener('click', function () {
                browseDirectory(drive.path).catch(showError);
            });
            driveList.appendChild(button);
        });
        browserModal.show();
    }

    document.getElementById('browseDiscoveryFolderBtn').addEventListener(
        'click',
        function () {
            openFolderBrowser().catch(showError);
        }
    );
    parentButton.addEventListener('click', function () {
        const parent = parentPath(currentBrowserPath);
        if (parent) browseDirectory(parent).catch(showError);
        else openFolderBrowser().catch(showError);
    });
    selectBrowserFolderButton.addEventListener('click', function () {
        requestJson(urls.selectFolder, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: currentBrowserPath })
        }).then(function (result) {
            pathInput.value = result.path;
            const root = roots.find(function (item) {
                return item.id === result.registered_root_id;
            });
            if (root) {
                selectRegisteredRoot(
                    root,
                    result.relative_path,
                    !result.relative_path
                ).catch(showError);
            } else {
                selectedRootId = null;
                startButton.disabled = true;
                clearSelectedJob(
                    'Registra esta carpeta para iniciar su descubrimiento.'
                );
            }
            browserModal.hide();
        }).catch(showError);
    });

    stopButton.addEventListener('click', function () {
        if (!activeJobId || stopInProgress) return;
        stopInProgress = true;
        stopButton.disabled = true;
        resumeButton.disabled = true;
        statusBox.textContent = 'Solicitando parada; esperando que termine la carpeta actual…';
        requestJson(jobUrl(urls.stop, activeJobId), { method: 'POST' })
            .then(function (result) {
                stopInProgress = false;
                showJob(result.job);
                return loadRoots();
            })
            .catch(function (error) {
                stopInProgress = false;
                showError(error);
                loadJob(activeJobId).catch(showError);
            });
    });

    resumeButton.addEventListener('click', function () {
        if (!activeJobId || resumeButton.disabled) return;
        resumeButton.disabled = true;
        requestJson(jobUrl(urls.resume, activeJobId), { method: 'POST' })
            .then(function (result) {
                showJob(result.job);
                return loadJob(activeJobId);
            })
            .catch(showError);
    });

    resetButton.addEventListener('click', function () {
        const confirmation = window.prompt(
            'Se vaciarán los datos del inventario multimedia, no el esquema ni los originales. ' +
            'Escribe REINICIAR INVENTARIO para continuar.'
        );
        if (confirmation !== 'REINICIAR INVENTARIO') return;
        resetButton.disabled = true;
        requestJson(urls.reset, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ confirmation: confirmation })
        }).then(function (result) {
            statusBox.textContent = result.message;
            activeJobId = null;
            activeJobRunning = false;
            selectedRootId = null;
            stopButton.disabled = true;
            resumeButton.disabled = true;
            return loadRoots();
        }).catch(showError).finally(function () {
            resetButton.disabled = false;
        });
    });

    registerButton.addEventListener('click', function () {
        if (registerInProgress) return;
        registerInProgress = true;
        registerButton.disabled = true;
        const payload = {
            root_path: pathInput.value.trim(),
            include_subfolders: includeSubfoldersInput.checked
        };
        if (labelInput.value.trim()) payload.label = labelInput.value.trim();
        requestJson(urls.register, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        }).then(function (result) {
            return requestJson(urls.roots).then(function (rootsResult) {
                roots = rootsResult.roots;
                renderRoots();
                const root = roots.find(function (item) {
                    return item.id === result.id;
                });
                return selectRegisteredRoot(root, '', true).then(function () {
                    statusBox.textContent = 'Carpeta registrada correctamente.';
                });
            });
        }).catch(showError).finally(function () {
            registerInProgress = false;
            registerButton.disabled = false;
        });
    });

    startButton.addEventListener('click', function () {
        if (!selectedRootId || startButton.disabled) return;
        requestJson(urls.start, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ root_id: selectedRootId })
        }).then(function (result) {
            return loadJob(result.job.id);
        }).catch(showError);
    });

    pathInput.addEventListener('input', function () {
        selectedRootId = null;
        registrationDirty = true;
        startButton.disabled = true;
        clearSelectedJob(
            'Registra esta carpeta para iniciar su descubrimiento.'
        );
    });
    labelInput.addEventListener('input', function () {
        if (selectedRootId) {
            registrationDirty = true;
            startButton.disabled = true;
        }
    });
    includeSubfoldersInput.addEventListener('change', function () {
        if (selectedRootId) {
            registrationDirty = true;
            startButton.disabled = true;
        }
    });

    loadRoots().catch(showError);
});
