(async () => {
    const cells = document.querySelectorAll('[data-scan-id]');
    if (!cells.length) return;
    const url = document.querySelector('[data-scan-inventory]').dataset.scanInventory;
    const number = new Intl.NumberFormat('es-ES');
    let rows;
    try {
        const response = await fetch(url, { cache: 'no-store' });
        if (!response.ok) throw new Error();
        rows = await response.json();
    } catch {
        for (const cell of cells) cell.textContent = 'Inventario no disponible';
        return;
    }
    for (const cell of cells) {
        const row = rows[cell.dataset.scanId];
        if (!row) {
            cell.textContent = 'Sin inventariar';
            continue;
        }
        cell.textContent = (row.partial ? 'Inventario parcial' : 'Inventariada') +
            ' · ' + number.format(row.files) + ' archivos';
        if (row.direct_only) cell.append(' · Sin subcarpetas');
        if (!row.media) {
            cell.append(' · Sin archivos multimedia');
            continue;
        }
        const badges = document.createElement('div');
        badges.className = 'd-flex flex-wrap gap-1 mt-1';
        for (const [label, done, total] of [
            ['SHA-256', row.sha, row.media], ['EXIF', row.exif, row.media],
            ['Visual', row.visual, row.images]
        ]) {
            const badge = document.createElement('span');
            const color = !total ? 'secondary' : done === total ? 'success' : done ? 'warning text-dark' : 'secondary';
            badge.className = 'badge bg-' + color;
            badge.textContent = label + ' ' + (total ? number.format(done) + '/' + number.format(total) : '—');
            badge.title = !total ? 'Sin imágenes con SHA-256 vigente'
                : done === total ? 'Al día' : 'Faltan resultados vigentes';
            badges.append(badge);
        }
        cell.append(badges);
    }
})();
