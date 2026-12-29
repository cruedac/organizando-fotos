document.addEventListener('DOMContentLoaded', function () {
    const root = document.getElementById('duplicateReview');
    if (!root) return;

    const groupsUrl = root.dataset.groupsUrl;
    const reference = root.dataset.reference;
    const reviewUrl = root.dataset.reviewUrl;
    const thumbnailUrl = root.dataset.thumbnailUrl;
    const groupsElement = document.getElementById('duplicateGroups');
    const errorElement = document.getElementById('duplicateReviewError');
    let page = 1;
    const perPage = 20;
    const filesPerPage = 24;

    function formatBytes(value) {
        let size = Number(value || 0);
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        let index = 0;
        while (size >= 1024 && index < units.length - 1) {
            size /= 1024;
            index += 1;
        }
        return size.toFixed(index ? 1 : 0) + ' ' + units[index];
    }

    async function requestJson(url, options) {
        const response = await fetch(url, options || {});
        if (!response.headers.get('content-type')?.includes('application/json')) {
            throw new Error('El servidor no pudo atender la solicitud (HTTP ' + response.status +
                '). Reinicia la aplicación y vuelve a cargar la página.');
        }
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'No se pudo completar la solicitud.');
        return result;
    }

    function groupUrl(digest) {
        return reviewUrl.replace('__digest__', encodeURIComponent(digest));
    }

    function showError(message) {
        errorElement.textContent = message;
        errorElement.classList.remove('d-none');
    }

    function clearError() {
        errorElement.textContent = '';
        errorElement.classList.add('d-none');
    }

    function appendText(parent, tag, className, text) {
        const element = document.createElement(tag);
        if (className) element.className = className;
        element.textContent = text == null ? '—' : String(text);
        parent.appendChild(element);
        return element;
    }

    function renderFile(file, digest) {
        const card = document.createElement('article');
        card.className = 'col-12 col-md-6 col-xl-4';

        const panel = document.createElement('div');
        panel.className = 'border rounded p-3 h-100';
        const imageHolder = document.createElement('div');
        imageHolder.className = 'd-flex align-items-center justify-content-center bg-light rounded mb-2';
        imageHolder.style.minHeight = '180px';
        if (file.media_type === 'image') {
            const image = document.createElement('img');
            image.loading = 'lazy';
            image.decoding = 'async';
            image.alt = 'Miniatura de ' + file.filename;
            image.className = 'img-fluid rounded';
            image.style.maxHeight = '220px';
            image.src = thumbnailUrl.replace(/\/0\/thumbnail$/, '/' + file.id + '/thumbnail') + '?v=' + digest;
            image.addEventListener('error', function () {
                image.remove();
                appendText(imageHolder, 'span', 'text-muted small p-3', 'Miniatura no disponible');
            }, { once: true });
            imageHolder.appendChild(image);
        } else {
            appendText(imageHolder, 'span', 'text-muted text-center p-3',
                'Vista previa no disponible · ' + (file.extension || 'archivo'));
        }

        appendText(panel, 'h3', 'h6', file.filename);
        if (reference) appendText(panel, 'span', 'badge mb-2 ' + (file.in_reference ? 'bg-primary' : 'bg-secondary'),
            file.in_reference ? 'Carpeta de referencia' : 'Otra ubicación');
        const details = document.createElement('div');
        details.className = 'row g-1 small mb-2';
        appendText(details, 'div', 'col-6 text-muted', file.location_label);
        appendText(details, 'div', 'col-6 text-end', file.source);
        appendText(details, 'div', 'col-6', formatBytes(file.size_bytes) + ' · ' + (file.extension || ''));
        appendText(details, 'div', 'col-6 text-end', file.width && file.height
            ? file.width + ' × ' + file.height + ' px'
            : 'Dimensiones —');
        appendText(details, 'div', 'col-6 text-muted', 'Disponibilidad');
        appendText(details, 'div', 'col-6 text-end', {
            available: 'Disponible',
            unavailable: 'No disponible',
            checking: 'Comprobando ubicación'
        }[file.availability] || file.availability);
        appendText(details, 'div', 'col-6 text-muted', 'Modificado');
        appendText(details, 'div', 'col-6 text-end', file.modified_at || '—');
        appendText(details, 'div', 'col-6 text-muted', 'Captura');
        appendText(details, 'div', 'col-6 text-end', file.captured_at || '—');
        if (file.decision_updated_at) {
            appendText(details, 'div', 'col-6 text-muted', 'Decisión guardada');
            appendText(details, 'div', 'col-6 text-end', file.decision_updated_at);
        }

        const pathText = appendText(panel, 'div', 'small text-break mb-2', file.path);
        pathText.setAttribute('aria-label', 'Ruta completa');
        const hashDetails = document.createElement('details');
        appendText(hashDetails, 'summary', 'small', 'Mostrar SHA-256');
        appendText(hashDetails, 'code', 'small text-break', digest);

        const label = document.createElement('label');
        label.className = 'form-label small fw-semibold mt-2';
        label.textContent = 'Decisión';
        const select = document.createElement('select');
        select.className = 'form-select form-select-sm';
        select.dataset.fileId = String(file.id);
        [
            ['undecided', 'Sin decidir'],
            ['keep', 'Conservar'],
            ['candidate', 'Candidata (no se borra)']
        ].forEach(function (optionDetails) {
            const option = document.createElement('option');
            option.value = optionDetails[0];
            option.textContent = optionDetails[1];
            select.appendChild(option);
        });
        select.value = file.decision;
        label.appendChild(select);
        const save = document.createElement('button');
        save.type = 'button';
        save.className = 'btn btn-sm btn-outline-primary mt-2';
        save.textContent = 'Guardar decisión';
        save.addEventListener('click', async function () {
            save.disabled = true;
            clearError();
            try {
                await requestJson(groupUrl(digest), {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        file_id: Number(select.dataset.fileId),
                        state: select.value
                    })
                });
                await loadGroups();
            } catch (error) {
                showError(error.message);
                save.disabled = false;
            }
        });

        const openFolder = document.createElement('button');
        openFolder.type = 'button';
        openFolder.className = 'btn btn-sm btn-outline-primary mb-2';
        openFolder.textContent = 'Abrir carpeta';
        openFolder.title = 'Abrir en el Explorador de Windows · ' + file.path;
        const folderError = document.createElement('div');
        folderError.className = 'text-danger small';
        folderError.setAttribute('role', 'alert');
        openFolder.addEventListener('click', async () => {
            openFolder.disabled = true;
            folderError.textContent = '';
            try {
                let url = groupsUrl + '/' + file.id + '/open-folder';
                let body = {};
                // Older running instances only expose the shared folder opener.
                if (!root.dataset.folderUrl) {
                    if (!['localhost', '127.0.0.1', '[::1]'].includes(location.hostname)) {
                        throw new Error('Abre la aplicación desde el equipo Windows que contiene las fotos.');
                    }
                    const end = Math.max(file.path.lastIndexOf('\\'), file.path.lastIndexOf('/'));
                    if (end < 0) throw new Error('No se pudo identificar la carpeta de la foto.');
                    url = '/tables/open-folder';
                    body = { path: file.path.slice(0, end + 1) };
                }
                await requestJson(url, {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
                });
            } catch (error) {
                folderError.textContent = error.message;
            } finally {
                openFolder.disabled = false;
            }
        });
        panel.append(imageHolder, openFolder, folderError, details, pathText, hashDetails, label, save);
        card.appendChild(panel);
        return card;
    }

    async function loadGroupFiles(group, content, memberPage) {
        content.replaceChildren();
        appendText(content, 'p', 'small text-muted', 'Cargando copias…');
        const params = new URLSearchParams({
            page: String(memberPage),
            per_page: String(filesPerPage)
        });
        try {
            if (reference) params.set('reference', reference);
            const result = await requestJson(groupUrl(group.sha256) + '?' + params.toString());
            content.replaceChildren();
            appendText(content, 'p', 'small text-muted',
                result.file_count + ' copias · SHA-256 ' + result.sha256);
            const cards = document.createElement('div');
            cards.className = 'row g-3';
            result.files.forEach(function (file) {
                cards.appendChild(renderFile(file, group.sha256));
            });
            content.appendChild(cards);

            const pagination = document.createElement('div');
            pagination.className = 'd-flex justify-content-between align-items-center mt-3';
            const previous = document.createElement('button');
            previous.type = 'button';
            previous.className = 'btn btn-sm btn-outline-secondary';
            previous.textContent = 'Copias anteriores';
            previous.disabled = result.page <= 1;
            previous.addEventListener('click', function () {
                loadGroupFiles(group, content, result.page - 1);
            });
            const totalPages = Math.max(1, Math.ceil(result.total / result.per_page));
            appendText(pagination, 'span', 'small text-muted',
                'Copias ' + result.page + ' de ' + totalPages);
            const next = document.createElement('button');
            next.type = 'button';
            next.className = 'btn btn-sm btn-outline-secondary';
            next.textContent = 'Copias siguientes';
            next.disabled = result.page >= totalPages;
            next.addEventListener('click', function () {
                loadGroupFiles(group, content, result.page + 1);
            });
            pagination.prepend(previous);
            pagination.appendChild(next);
            content.appendChild(pagination);
        } catch (error) {
            content.replaceChildren();
            appendText(content, 'p', 'text-danger', error.message);
        }
    }

    function renderGroup(group) {
        const section = document.createElement('details');
        section.className = 'card mb-3';
        const header = document.createElement('summary');
        header.className = 'card-header d-flex flex-wrap justify-content-between gap-2';
        const title = document.createElement('span');
        title.className = 'fw-semibold';
        title.textContent = group.file_count + ' copias · ' +
            formatBytes(group.recoverable_bytes) + ' potencialmente recuperables';
        const state = document.createElement('span');
        state.className = group.reviewed ? 'badge bg-success' : 'badge bg-secondary';
        state.textContent = group.reviewed ? 'Revisado' : 'Pendiente';
        header.append(title, state);

        const note = document.createElement('div');
        note.className = 'card-body pb-0';
        appendText(note, 'p', 'small text-muted mb-0',
            group.recommendation.reason + ' · Cualquier copia es equivalente.');
        const content = document.createElement('div');
        content.className = 'card-body';
        section.addEventListener('toggle', function () {
            if (section.open) loadGroupFiles(group, content, 1);
            else content.replaceChildren();
        });
        section.append(header, note, content);
        return section;
    }

    const target = document.getElementById('duplicateTarget');
    const apply = document.getElementById('duplicateApply');
    const outcome = document.getElementById('duplicateOutcome');
    let filteredUrl;
    let groupCount = 0;
    let saving = false;
    let requestId = 0;

    const del = name => document.getElementById('delete' + name);
    const dialog = del('Dialog');
    let deleteUrl, token, firstId;
    function submitStep(step) {
        return requestJson(deleteUrl, {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({step, token, word: del('Word').value})
        });
    }
    del('Copies').onclick = async () => {
        deleteUrl = filteredUrl.replace('?', '/delete?');
        del('Word').value = '';
        del('Result').textContent = 'Comprobando candidatas…';
        del('Copies').disabled = true;
        try {
            const result = await submitStep('preview');
            token = result.token;
            const files = result.files;
            firstId = files[0].id;
            const folders = new Set(files.map(file => file.folder));
            del('Title').textContent = 'Primer aviso · Todas las páginas filtradas';
            del('Warning').textContent = 'Se eliminarán definitivamente del disco y del inventario ' +
                files.length + ' archivos (' + formatBytes(files.reduce((n, f) => n + f.size, 0)) +
                '). No pasarán por la papelera.';
            del('Folders').textContent = folders.size === 1 ? files[0].folder :
                'Atención, se eliminarán archivos de ' + folders.size + ' carpetas distintas.';
            del('Open').hidden = folders.size !== 1;
            del('Paths').replaceChildren(...files.map(file => {
                const li = document.createElement('li');
                li.textContent = file.path;
                return li;
            }));
            del('Label').hidden = true;
            del('Next').textContent = 'Continuar';
            del('Next').disabled = false;
            del('Feedback').textContent = '';
            del('Result').textContent = '';
            dialog.showModal();
        } catch (error) {
            del('Result').textContent = error.message;
        } finally {
            updateApply();
        }
    };
    del('Open').onclick = async () => {
        try {
            await requestJson(groupsUrl + '/' + firstId + '/open-folder', {
                method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}'
            });
        } catch (error) {
            del('Feedback').textContent = error.message;
        }
    };
    del('Cancel').onclick = () => dialog.close();
    dialog.oncancel = event => { if (saving) event.preventDefault(); };
    del('Word').oninput = () => { del('Next').disabled = saving || del('Word').value !== 'eliminar'; };
    del('Next').onclick = async () => {
        const first = del('Label').hidden;
        saving = true;
        del('Next').disabled = del('Cancel').disabled = del('Word').disabled = true;
        del('Feedback').textContent = first ? 'Verificando…' : 'Verificando y eliminando copias…';
        try {
            const result = await submitStep(first ? 'warn' : 'delete');
            if (first) {
                token = result.token;
                del('Title').textContent = 'Segundo aviso · Acción irreversible';
                del('Warning').textContent += ' Comprueba las rutas antes de confirmar.';
                del('Label').hidden = false;
                del('Next').textContent = 'Eliminar definitivamente';
                del('Feedback').textContent = '';
            } else {
                dialog.close();
                del('Result').textContent = 'Archivos eliminados del disco y del inventario: ' + result.deleted +
                    (result.stopped ? '. Operación detenida en ' + result.stopped + '. ' + result.reason : '');
                await loadGroups();
            }
        } catch (error) {
            del('Feedback').textContent = error.message + ' Cierra este aviso y revisa la selección.';
        } finally {
            saving = false;
            del('Cancel').disabled = del('Word').disabled = false;
            if (dialog.open) del('Word').focus();
            updateApply();
        }
    };

    function updateApply() {
        del('Copies').disabled = saving || !filteredUrl || !groupCount;
        if (apply) apply.disabled = saving || !target.value || !filteredUrl || !groupCount;
    }

    target?.addEventListener('change', updateApply);
    apply?.addEventListener('click', async () => {
        if (apply.disabled) return;
        const label = target.selectedOptions[0].textContent;
        if (!window.confirm(label + '\nSe revisarán ' + groupCount +
            ' grupos de todas las páginas filtradas. Se guardarán las decisiones sin borrar archivos. ¿Continuar?')) return;
        saving = true;
        target.disabled = true;
        updateApply();
        outcome.textContent = 'Guardando decisiones…';
        try {
            const result = await requestJson(filteredUrl, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ target: target.value })
            });
            target.value = '';
            page = 1;
            await loadGroups();
            outcome.textContent = 'Nuevas candidatas: ' + result.marked +
                ' · Nuevas copias para conservar: ' + result.kept + ' · Grupos omitidos: ' + result.skipped;
        } catch (error) {
            outcome.textContent = error.message;
        } finally {
            saving = false;
            target.disabled = false;
            updateApply();
        }
    });

    async function loadGroups() {
        const id = ++requestId;
        filteredUrl = null;
        if (outcome) outcome.textContent = '';
        updateApply();
        clearError();
        const params = new URLSearchParams({
            page: String(page),
            per_page: String(perPage),
            sort: document.getElementById('duplicateSort').value,
            order: document.getElementById('duplicateOrder').value,
            location: document.getElementById('duplicateLocation').value,
            review: document.getElementById('duplicateReviewState').value,
            min_copies: document.getElementById('minCopies').value || '2',
            min_size: document.getElementById('minRecoverable').value || '0'
        });
        const maxCopies = document.getElementById('maxCopies').value;
        const maxRecoverable = document.getElementById('maxRecoverable').value;
        if (maxCopies) params.set('max_copies', maxCopies);
        if (maxRecoverable) params.set('max_size', maxRecoverable);
        try {
            if (reference) params.set('reference', reference);
            const url = groupsUrl + '?' + params.toString();
            const result = await requestJson(url);
            if (id !== requestId) return;
            filteredUrl = url;
            groupCount = result.total;
            updateApply();
            if (reference) {
                const coverage = result.coverage;
                document.getElementById('duplicateCoverage').textContent = !coverage
                    ? 'Sin inventariar. Registra la carpeta y calcula SHA-256 para buscar duplicados.'
                    : !coverage.media ? 'No hay archivos multimedia registrados en esta carpeta.'
                    : (coverage.partial || coverage.direct_only || coverage.sha < coverage.media ? 'Búsqueda parcial. ' : '') +
                        coverage.sha.toLocaleString('es-ES') + ' de ' + coverage.media.toLocaleString('es-ES') +
                        ' archivos multimedia con SHA-256 vigente.' + (!coverage.sha ? ' Calcula SHA-256 en el inventario.' : '');
            }
            Object.keys(result.summary).forEach(function (key) {
                const element = document.querySelector('[data-summary="' + key + '"]');
                if (!element) return;
                element.textContent = key === 'recoverable_bytes'
                    ? formatBytes(result.summary[key])
                    : String(result.summary[key]);
            });
            groupsElement.replaceChildren();
            if (reference && !result.coverage?.sha) {
                appendText(groupsElement, 'p', 'text-muted', 'No hay archivos con SHA-256 vigente para comparar.');
            } else if (!result.groups.length) {
                appendText(groupsElement, 'p', 'text-muted',
                    'No hay grupos que coincidan con los filtros seleccionados.');
            } else {
                result.groups.forEach(function (group) {
                    groupsElement.appendChild(renderGroup(group));
                });
            }
            const pages = Math.max(1, Math.ceil(result.total / result.per_page));
            document.getElementById('duplicatePageStatus').textContent =
                'Página ' + result.page + ' de ' + pages + ' · ' + result.total + ' grupos';
            document.getElementById('duplicatePrevious').disabled = result.page <= 1;
            document.getElementById('duplicateNext').disabled = result.page >= pages;
        } catch (error) {
            if (id === requestId) showError(error.message);
        }
    }

    [
        'duplicateSort', 'duplicateOrder', 'duplicateLocation', 'duplicateReviewState',
        'minCopies', 'maxCopies', 'minRecoverable', 'maxRecoverable'
    ]
        .forEach(function (id) {
            document.getElementById(id).addEventListener('change', function () {
                page = 1;
                loadGroups();
            });
        });
    document.getElementById('refreshDuplicateGroups').addEventListener('click', loadGroups);
    document.getElementById('duplicatePrevious').addEventListener('click', function () {
        page = Math.max(1, page - 1);
        loadGroups();
    });
    document.getElementById('duplicateNext').addEventListener('click', function () {
        page += 1;
        loadGroups();
    });

    loadGroups();
});

document.addEventListener('DOMContentLoaded', () => {
    const panel = document.getElementById('visualReview');
    if (!panel) return;
    const form = document.getElementById('visualReviewForm');
    const selector = document.getElementById('visualReviewScope');
    const results = document.getElementById('visualReviewResults');
    const submit = form.querySelector('button');
    let sources = null;
    let inFlight = false;
    async function read(url) {
        const response = await fetch(url, { signal: AbortSignal.timeout(30000), cache: 'no-store' });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'HTTP ' + response.status);
        return data;
    }
    panel.addEventListener('toggle', async () => {
        if (!panel.open || sources || inFlight) return;
        inFlight = true;
        results.textContent = 'Cargando ámbitos…';
        try {
            ({ sources } = await read(panel.dataset.scopes));
            for (const scope of sources) selector.append(new Option(scope.label, scope.folder_id));
            try {
                const saved = localStorage.getItem('multimedia-inventory-scope');
                const scope = sources.find(item => [item.root_id, item.relative_path].join('|') === saved);
                if (scope) selector.value = String(scope.folder_id);
            } catch (_) {
                // The selector also works when storage is disabled.
            }
            selector.disabled = submit.disabled = !sources.length;
            results.textContent = sources.length ? '' : 'No hay ámbitos con un manifiesto activo.';
        } catch (error) {
            results.textContent = 'No se pudieron cargar los ámbitos. ' + error.message;
        } finally {
            inFlight = false;
        }
    });
    form.addEventListener('submit', async event => {
        event.preventDefault();
        const scope = sources?.find(item => String(item.folder_id) === selector.value);
        if (!scope || inFlight) return;
        submit.disabled = selector.disabled = inFlight = true;
        results.textContent = 'Consultando grupos visuales…';
        try {
            const params = new URLSearchParams({
                root_id: scope.root_id, generation: scope.generation, folder_id: scope.folder_id,
                level: document.getElementById('visualReviewLevel').value
            });
            const { groups } = await read(panel.dataset.groups + '?' + params);
            results.replaceChildren();
            if (!groups.length) results.textContent = 'No hay grupos para este umbral.';
            for (const group of groups) {
                const card = document.createElement('article');
                card.className = 'border rounded p-2 mb-2';
                const title = document.createElement('strong');
                title.textContent = (group.kind === 'visual_duplicate' ? 'Duplicados visuales' : 'Imágenes similares') +
                    ' · ' + group.file_count + ' archivos';
                const distance = document.createElement('div');
                distance.className = 'small text-muted';
                distance.textContent = 'Distancia máxima: pHash ' + group.max_phash_distance + ' / dHash ' + group.max_dhash_distance;
                const files = document.createElement('div');
                files.textContent = group.files.map(file => file.filename).join(' · ');
                card.append(title, distance, files);
                results.append(card);
            }
        } catch (error) {
            results.textContent = 'No se pudo consultar la similitud. ' + error.message;
        } finally {
            submit.disabled = selector.disabled = inFlight = false;
        }
    });
});
