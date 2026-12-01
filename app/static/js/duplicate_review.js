document.addEventListener('DOMContentLoaded', function () {
    const root = document.getElementById('duplicateReview');
    if (!root) return;

    const groupsUrl = root.dataset.groupsUrl;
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
            image.alt = 'Miniatura de ' + file.filename;
            image.className = 'img-fluid rounded';
            image.style.maxHeight = '220px';
            image.src = thumbnailUrl.replace(/\/0\/thumbnail$/, '/' + file.id + '/thumbnail');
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

        panel.append(imageHolder, details, pathText, hashDetails, label, save);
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

    async function loadGroups() {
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
            const result = await requestJson(groupsUrl + '?' + params.toString());
            Object.keys(result.summary).forEach(function (key) {
                const element = document.querySelector('[data-summary="' + key + '"]');
                if (!element) return;
                element.textContent = key === 'recoverable_bytes'
                    ? formatBytes(result.summary[key])
                    : String(result.summary[key]);
            });
            groupsElement.replaceChildren();
            if (!result.groups.length) {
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
            showError(error.message);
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
