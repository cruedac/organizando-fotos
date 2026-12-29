(() => {
    const modal = document.getElementById('backupModal');
    const form = modal.querySelector('form');
    const submit = form.querySelector('[type=submit]');
    const path = form.elements.target_path;
    const panel = document.getElementById('backupProgress');
    const bar = panel.querySelector('[role=progressbar]');
    const status = panel.querySelector('[role=status]');
    const cancel = form.querySelector('.btn-secondary');
    let busy = false;

    function show(percent, message, error = false) {
        panel.hidden = false;
        bar.style.width = percent + '%';
        bar.setAttribute('aria-valuenow', percent);
        bar.classList.toggle('bg-success', percent === 100);
        bar.classList.toggle('progress-bar-animated', !error && percent < 100);
        status.classList.toggle('text-danger', error);
        status.textContent = message;
    }

    function working(value) {
        busy = value;
        path.readOnly = value;
        form.querySelectorAll('button').forEach(button => button.disabled = value);
        submit.textContent = value ? 'Creando copia…' : 'Crear backup';
        panel.querySelector('.spinner-border').hidden = !value;
    }

    modal.addEventListener('hide.bs.modal', event => {
        if (busy) event.preventDefault();
    });
    modal.addEventListener('show.bs.modal', () => {
        panel.hidden = true;
        cancel.textContent = 'Cancelar';
    });
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (busy) return;
        working(true);
        show(0, 'Preparando la copia…');
        try {
            const response = await fetch(form.action, {
                method: 'POST', body: new FormData(form),
                headers: {Accept: 'application/x-ndjson'}
            });
            if (!response.ok || !response.headers.get('content-type')?.includes('application/x-ndjson')) {
                throw new Error();
            }
            const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
            let pending = '';
            while (true) {
                const {value, done} = await reader.read();
                if (done) throw new Error();
                const lines = (pending + value).split('\n');
                pending = lines.pop();
                for (const line of lines) {
                    const data = JSON.parse(line);
                    if (data.error) {
                        show(0, data.error, true);
                        return;
                    }
                    show(data.percent, data.message);
                    if (data.done) {
                        cancel.textContent = 'Cerrar';
                        return;
                    }
                }
            }
        } catch {
            show(0, 'Se perdió la comunicación. Comprueba el archivo de destino antes de repetir la copia.', true);
        } finally {
            working(false);
        }
    });
})();
