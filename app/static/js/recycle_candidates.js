(() => {
    const all = document.getElementById('selectPage');
    const button = document.getElementById('recycle');
    const progress = document.getElementById('progressText');
    const boxes = Array.from(document.querySelectorAll('.recycle-photo'));
    const selected = () => boxes.filter(box => box.checked && !box.disabled);

    function update() {
        const count = selected().length;
        document.getElementById('selectedCount').textContent = count;
        button.disabled = !count;
        all.checked = count > 0 && count === boxes.filter(box => !box.disabled).length;
        all.indeterminate = count > 0 && !all.checked;
    }

    boxes.forEach(box => box.addEventListener('change', update));
    all.addEventListener('change', () => {
        boxes.forEach(box => { if (!box.disabled) box.checked = all.checked; });
        update();
    });
    button.addEventListener('click', async () => {
        const batch = selected();
        if (!batch.length || !confirm('¿Enviar a la papelera de Windows las ' + batch.length +
            ' fotos seleccionadas? Se verificarán ambas copias antes de cada envío.')) return;
        all.disabled = button.disabled = true;
        boxes.forEach(box => { box.disabled = true; });
        let done = 0;
        for (const [index, box] of batch.entries()) {
            progress.textContent = 'Comprobando ' + (index + 1) + ' de ' + batch.length;
            const status = box.closest('label').querySelector('[role="status"]');
            const { url, path, digest } = box.dataset;
            try {
                const response = await fetch(url, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ path, sha256: digest, confirm: true })
                });
                const result = await response.json();
                if (!response.ok || !result.recycled) {
                    status.textContent = result.error || 'Operación sin confirmar.';
                    if (response.status !== 409) break;
                    continue;
                }
                box.checked = false;
                status.textContent = 'En la papelera';
                done++;
            } catch {
                status.textContent = 'Sin respuesta. Comprueba la papelera antes de continuar.';
                break;
            }
        }
        document.getElementById('selectedCount').textContent = batch.length - done;
        all.checked = false;
        all.indeterminate = false;
        progress.textContent = 'Enviadas: ' + done + ' de ' + batch.length + '. ';
        const refresh = document.createElement('a');
        refresh.href = location.href;
        refresh.textContent = 'Actualizar lista';
        progress.append(refresh);
    });
    update();
})();
