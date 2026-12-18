"""Dedicated subprocess entry point for multimedia folder discovery."""
from __future__ import annotations

import os
import sys
import time
import traceback

from flask import Flask

from app import db
from app.sqlite_runtime import init_sqlite, require_existing_database
from app.models.multimedia import MultimediaDiscoveryJob
from app.services.multimedia_folder_discovery import run_discovery_job


def _create_worker_app(database_uri: str, *, existing_only=False) -> Flask:
    app = Flask(__name__)
    app.config.update(
        SQLALCHEMY_DATABASE_URI=database_uri,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        TESTING=False,
    )
    if log_dir := os.environ.get('MULTIMEDIA_WORKER_LOG_DIR'):
        app.config['MULTIMEDIA_WORKER_LOG_DIR'] = log_dir
    db.init_app(app)
    with app.app_context():
        if existing_only:
            require_existing_database(db.engine)
        init_sqlite(db.engine)
    return app


def run_worker(
    job_id: int,
    scan_token: str,
    owner_token: str,
    database_uri: str,
) -> int:
    app = None
    operation = 'inicializar Flask y la conexión SQLite'
    try:
        app = _create_worker_app(database_uri, existing_only=True)
        operation = 'esperar a que Flask registre la identidad del worker'
        deadline = time.monotonic() + 30
        last_observed_state = 'trabajo no consultado'
        while time.monotonic() < deadline:
            with app.app_context():
                job = db.session.get(MultimediaDiscoveryJob, job_id)
                if job is None:
                    return 1
                if job.scan_token != scan_token:
                    return 1
                owner_matches = job.worker_owner_token == owner_token
                pid_matches = job.worker_pid == os.getpid()
                last_observed_state = (
                    'estado={}, pid_registrado={}, pid_coincide={}, '
                    'token_de_propietario_coincide={}'
                ).format(
                    job.status,
                    job.worker_pid,
                    pid_matches,
                    owner_matches,
                )
                if (
                    pid_matches
                    and owner_matches
                    and job.status in ('pending', 'stopping')
                ):
                    break
            time.sleep(0.05)
        else:
            raise RuntimeError(
                'Se agotó el tiempo de espera del registro del worker; {}'
                .format(last_observed_state)
            )

        operation = 'ejecutar el descubrimiento'
        run_discovery_job(app, job_id, expected_token=scan_token)
        return 0
    except Exception:
        print(
            'Error en worker multimedia PID {} (trabajo {}, operación: {}).'
            .format(os.getpid(), job_id, operation),
            file=sys.stderr,
        )
        traceback.print_exc(file=sys.stderr)
        return 1
    finally:
        if app is not None:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()


if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise SystemExit('Uso: multimedia_folder_worker JOB_ID TOKEN OWNER_TOKEN')
    raise SystemExit(run_worker(
        int(sys.argv[1]),
        sys.argv[2],
        sys.argv[3],
        os.environ['MULTIMEDIA_DISCOVERY_DATABASE_URI'],
    ))
