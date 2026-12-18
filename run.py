import socket

from app import create_app

if __name__ == '__main__':
    # En Windows dos servidores de desarrollo pueden compartir el puerto.
    with socket.socket() as probe:
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(('127.0.0.1', 5000))
        except OSError as exc:
            raise SystemExit(
                f'No se puede abrir 127.0.0.1:5000. Cierra la instancia anterior y vuelve a iniciar. {exc}'
            ) from exc

app = create_app()

if __name__ == '__main__':
    app.run(port=5000, use_reloader=False)
