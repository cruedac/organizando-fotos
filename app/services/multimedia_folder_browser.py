"""Bounded filesystem access for the local multimedia folder picker."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import sysconfig
from pathlib import Path, PureWindowsPath

from flask import current_app

FOLDER_BROWSER_TIMEOUT_SECONDS = 5


class FolderBrowserError(Exception):
    def __init__(self, message: str, status_code: int):
        super().__init__(message)
        self.status_code = status_code


def _worker_command_environment() -> tuple[list, dict]:
    environment = os.environ.copy()
    executable = sys.executable
    if os.name == 'nt':
        base_executable = getattr(sys, '_base_executable', None)
        if (
            base_executable
            and os.path.normcase(os.path.abspath(base_executable))
            != os.path.normcase(os.path.abspath(sys.executable))
        ):
            executable = base_executable
            paths = [
                sysconfig.get_path('purelib'),
                sysconfig.get_path('platlib'),
            ]
            if environment.get('PYTHONPATH'):
                paths.append(environment['PYTHONPATH'])
            environment['PYTHONPATH'] = os.pathsep.join(
                path for path in paths if path
            )
    project_root = str(Path(__file__).resolve().parents[2])
    command = [
        executable,
        '-m',
        'app.services.multimedia_folder_browser_worker',
    ]
    return command, environment | {'MULTIMEDIA_PROJECT_ROOT': project_root}


def _request_filesystem(operation: str, path: str | None = None) -> dict:
    command, environment = _worker_command_environment()
    try:
        completed = subprocess.run(
            command,
            input=json.dumps({'operation': operation, 'path': path}),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            timeout=FOLDER_BROWSER_TIMEOUT_SECONDS,
            cwd=environment.pop('MULTIMEDIA_PROJECT_ROOT'),
            env=environment,
            close_fds=True,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise FolderBrowserError(
            'La unidad seleccionada no responde. Comprueba que esté disponible.',
            503,
        ) from exc
    except OSError as exc:
        current_app.logger.warning(
            'No se pudo iniciar el proceso temporal del explorador (%s).',
            type(exc).__name__,
        )
        raise FolderBrowserError(
            'No se pudo consultar el sistema de archivos.',
            503,
        ) from exc

    if completed.returncode != 0:
        current_app.logger.error(
            'El proceso temporal del explorador falló (código %s).',
            completed.returncode,
        )
        raise FolderBrowserError(
            'No se pudo consultar la carpeta seleccionada.',
            503,
        )
    try:
        result = json.loads(completed.stdout)
    except (TypeError, ValueError) as exc:
        current_app.logger.error(
            'El proceso temporal del explorador devolvió una respuesta inválida.'
        )
        raise FolderBrowserError(
            'No se pudo consultar la carpeta seleccionada.',
            503,
        ) from exc
    if not result.get('ok'):
        status_code = {
            'invalid': 400,
            'missing': 404,
            'permission': 403,
            'not_directory': 400,
            'unavailable': 503,
        }.get(result.get('error'), 400)
        messages = {
            400: 'La ruta seleccionada no es válida.',
            403: 'No hay permisos para consultar esa carpeta.',
            404: 'La carpeta ya no está disponible.',
            503: 'La unidad seleccionada no responde.',
        }
        raise FolderBrowserError(messages[status_code], status_code)
    return result


def list_available_drives() -> list:
    return _request_filesystem('drives')['drives']


def _normalize_absolute_path(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or '\x00' in value:
        raise FolderBrowserError('La ruta seleccionada no es válida.', 400)
    if '..' in Path(value).parts or '..' in PureWindowsPath(value).parts:
        raise FolderBrowserError('La ruta seleccionada no es válida.', 400)
    if not os.path.isabs(value) and not PureWindowsPath(value).is_absolute():
        raise FolderBrowserError('La ruta debe ser absoluta.', 400)
    if os.name == 'nt':
        return os.path.normcase(os.path.normpath(value))
    return os.path.normpath(value)


def list_directory(path: str) -> dict:
    return _request_filesystem('list', _normalize_absolute_path(path))


def validate_directory(path: str) -> dict:
    return _request_filesystem('validate', _normalize_absolute_path(path))
