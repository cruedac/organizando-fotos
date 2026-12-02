"""Small persistent activity journal independent from the SQLite job store."""
from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from flask import current_app, has_app_context

from app import db

logger = logging.getLogger(__name__)
_activity_lock = threading.Lock()
MAX_ACTIVITY_BYTES = 512 * 1024
MAX_ACTIVITY_EVENTS = 300


def worker_activity_directory(app) -> Path:
    configured = app.config.get('MULTIMEDIA_WORKER_LOG_DIR')
    return Path(configured).resolve() if configured else (
        Path(app.instance_path).parent / 'logs' / 'multimedia-workers'
    )


def _activity_path(job_type: str, job_id: int) -> Path:
    if job_type not in ('inventory', 'visual', 'discovery'):
        raise ValueError('Tipo de trabajo no válido.')
    if type(job_id) is not int or job_id < 1:
        raise ValueError('Identificador de trabajo no válido.')
    if has_app_context():
        database = db.engine.url.database
        if database and database != ':memory:':
            identity = os.path.normcase(os.path.abspath(database))
        else:
            identity = str(id(current_app._get_current_object()))
        namespace = sha256(identity.encode('utf-8')).hexdigest()[:24]
        log_dir = worker_activity_directory(current_app) / namespace
    else:
        log_dir = Path(__file__).resolve().parents[2] / 'logs' / 'multimedia-workers'
    return log_dir / '{}-{}.jsonl'.format(job_type, job_id)


def record_worker_event(
    job_type: str,
    job_id: int,
    event: str,
    phase: str,
    *,
    item: str | None = None,
    message: str | None = None,
    worker_pid: int | None = -1,
) -> bool:
    path = _activity_path(job_type, job_id)
    record = {
        'timestamp': datetime.utcnow().isoformat() + 'Z',
        'event': event,
        'phase': phase,
        'item': item,
        'message': message,
        'recorder_pid': os.getpid(),
        'worker_pid': os.getpid() if worker_pid == -1 else worker_pid,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False) + '\n'
        with _activity_lock:
            if path.exists() and path.stat().st_size >= MAX_ACTIVITY_BYTES:
                existing = path.read_text(encoding='utf-8').splitlines()
                retained = existing[-(MAX_ACTIVITY_EVENTS - 1):]
                temporary = path.with_suffix('.tmp')
                temporary.write_text(
                    '\n'.join(retained) + ('\n' if retained else ''),
                    encoding='utf-8',
                )
                os.replace(temporary, path)
            with path.open('a', encoding='utf-8') as stream:
                stream.write(line)
                stream.flush()
        return True
    except OSError:
        logger.exception(
            'No se pudo persistir actividad de worker %s/%s en %s',
            job_type,
            job_id,
            path,
        )
        return False


def get_worker_events(
    job_type: str, job_id: int, limit: int = 20, *, since: datetime | None = None,
) -> list:
    if type(limit) is not int or not 1 <= limit <= MAX_ACTIVITY_EVENTS:
        raise ValueError('El límite de eventos está fuera del rango permitido.')
    path = _activity_path(job_type, job_id)
    try:
        if not path.exists():
            return []
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        logger.exception(
            'No se pudo leer actividad de worker %s/%s desde %s',
            job_type,
            job_id,
            path,
        )
        return []
    events = []
    cutoff = since.isoformat(timespec='microseconds') + 'Z' if since else None
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            logger.warning('Línea de actividad inválida en %s', path)
            continue
        if not isinstance(event, dict):
            continue
        timestamp = event.get('timestamp')
        if cutoff and (not isinstance(timestamp, str) or timestamp < cutoff):
            continue
        events.append(event)
        if len(events) == limit:
            break
    return list(reversed(events))
