document.addEventListener('DOMContentLoaded', function () {
    const dashboard = document.getElementById('inventoryDashboard');
    if (!dashboard) return;

    const url = {
        roots: dashboard.dataset.rootsUrl,
        folder: dashboard.dataset.folderUrl,
        jobs: dashboard.dataset.jobsUrl,
        overview: dashboard.dataset.overviewUrl,
        files: dashboard.dataset.filesUrl,
        duplicates: dashboard.dataset.duplicatesUrl,
        visualGroups: dashboard.dataset.visualGroupsUrl,
        resume: dashboard.dataset.resumeUrl,
        inventoryStart: dashboard.dataset.inventoryStartUrl,
        visualStart: dashboard.dataset.visualStartUrl
    };
    const visualEnabled = dashboard.dataset.visualEnabled === 'true';
    const rootSelect = document.getElementById('allowedRoot');
    const relativePathInput = document.getElementById('relativePath');
    const selectedFolder = document.getElementById('selectedFolder');
    const errorBox = document.getElementById('dashboardError');
    const folderModal = new bootstrap.Modal(document.getElementById('inventoryFolderModal'));
    let activeRoot = null;
    let browsePath = '';
    let page = 1;
    let pollTimer = null;
    let polling = false;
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
        const response = await fetch(target, options || {});
        const body = await response.json();
        if (!response.ok) throw new Error(body.error || 'La solicitud no se pudo completar.');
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

    function selectedFolderLabel() {
        const suffix = relativePathInput.value ? ' / ' + relativePathInput.value : '';
        selectedFolder.value = activeRoot ? activeRoot.name + suffix : 'Selecciona una raíz';
    }

    async function loadRoots() {
        const result = await requestJson(url.roots);
        rootSelect.replaceChildren();
        const available = result.roots.filter(function (root) { return root.available; });
        result.roots.forEach(function (root) {
            const option = document.createElement('option');
            option.value = String(root.id);
            option.textContent = root.name + (root.available ? '' : ' (no disponible)');
            option.disabled = !root.available;
            rootSelect.appendChild(option);
        });
        if (!available.length) {
            rootSelect.disabled = true;
            document.getElementById('browseFoldersBtn').disabled = true;
            showError('No hay raíces disponibles. Configura MULTIMEDIA_ALLOWED_ROOTS con carpetas accesibles desde el servidor.');
            return;
        }
        activeRoot = available[0];
        rootSelect.value = String(activeRoot.id);
        selectedFolderLabel();
        document.getElementById('browseFoldersBtn').disabled = false;
        document.getElementById('startInventoryBtn').disabled = false;
        document.getElementById('refreshResultsBtn').disabled = false;
        await refreshDashboard();
    }

    async function browseDirectories(path) {
        browsePath = path || '';
        const folderBase = url.folder.replace(/\/0$/, '/' + activeRoot.id);
        const params = new URLSearchParams();
        if (browsePath) params.set('path', browsePath);
        const result = await requestJson(folderBase + (params.toString() ? '?' + params : ''));
        document.getElementById('folderCurrentPath').textContent =
            activeRoot.name + (browsePath ? ' / ' + browsePath : ' /');
        document.getElementById('folderParentBtn').disabled = !browsePath;
        const list = document.getElementById('folderDirectoryList');
        list.replaceChildren();
        if (!result.directories.length) {
            const empty = document.createElement('p');
            empty.className = 'text-muted mb-0';
            empty.textContent = 'No hay subcarpetas disponibles.';
            list.appendChild(empty);
        }
        result.directories.forEach(function (directory) {
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'list-group-item list-group-item-action';
            button.textContent = '📁 ' + directory.name;
            button.addEventListener('click', function () {
                browseDirectories(directory.relative_path).catch(function (error) {
                    showError(error.message);
                });
            });
            list.appendChild(button);
        });
        folderModal.show();
    }

    async function loadJobs() {
        const result = await requestJson(queryUrl(url.jobs));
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
            addCell(row, job.status);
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
                const wrapper = document.createElement('div');
                wrapper.className = 'mb-3';
                const label = document.createElement('div');
                label.className = 'd-flex justify-content-between small mb-1';
                const title = document.createElement('span');
                title.textContent = (job.type === 'visual' ? 'Análisis visual' : 'Inventario') +
                    ' · ' + job.status + (job.last_filename ? ' · ' + job.last_filename : '');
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
                detail.textContent = 'Encontrados/seleccionados: ' + job.files_found +
                    ' · procesados: ' + job.files_processed +
                    ' · omitidos: ' + job.files_skipped +
                    ' · pendientes: ' + job.files_pending +
                    ' · errores: ' + job.files_with_errors;
                wrapper.append(label, bar, detail);
                progress.appendChild(wrapper);
            }
        });

        document.getElementById('startInventoryBtn').disabled = hasActiveJob;
        const visualButton = document.getElementById('startVisualBtn');
        if (visualButton) visualButton.disabled = hasActiveJob || !visualEnabled;
        if (hasActiveJob && !pollTimer) startPolling();
        document.getElementById('pollingStatus').textContent = polling
            ? 'Actualizando cada 3 segundos'
            : 'Actualización detenida';
        if (!hasActiveJob && pollTimer) {
            window.clearInterval(pollTimer);
            pollTimer = null;
            polling = false;
            document.getElementById('pollingStatus').textContent = 'Actualización detenida';
            await refreshResults();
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
        if (!activeRoot) return;
        clearError();
        const isVisual = type === 'visual';
        const payload = {
            root_id: activeRoot.id,
            relative_path: relativePathInput.value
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
            try {
                const active = await loadJobs();
                if (active) {
                    await Promise.all([refreshOverview(), refreshFiles()]);
                    if (visualJobRunning) await refreshVisualGroups();
                }
            } catch (error) {
                showError(error.message);
            }
        }, 3000);
    }

    rootSelect.addEventListener('change', function () {
        activeRoot = {
            id: Number(rootSelect.value),
            name: rootSelect.options[rootSelect.selectedIndex].textContent.replace(' (no disponible)', '')
        };
        relativePathInput.value = '';
        page = 1;
        selectedFolderLabel();
        refreshDashboard();
    });

    document.getElementById('browseFoldersBtn').addEventListener('click', function () {
        if (!activeRoot) return;
        browseDirectories(relativePathInput.value).catch(function (error) { showError(error.message); });
    });
    document.getElementById('folderParentBtn').addEventListener('click', function () {
        const parts = browsePath.split(/[\\/]/).filter(Boolean);
        parts.pop();
        browseDirectories(parts.join('/')).catch(function (error) { showError(error.message); });
    });
    document.getElementById('selectCurrentFolderBtn').addEventListener('click', function () {
        relativePathInput.value = browsePath;
        selectedFolderLabel();
        page = 1;
        folderModal.hide();
        refreshDashboard();
    });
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

    loadRoots().catch(function (error) { showError(error.message); });
});
