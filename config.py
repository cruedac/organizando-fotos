import os
from pathlib import Path

# Hacer opcional python-dotenv para entornos limitados
try:
    from dotenv import load_dotenv  # type: ignore
except Exception:  # ImportError o cualquier fallo
    def load_dotenv(*args, **kwargs):  # type: ignore
        return False

# Cargar variables de entorno si está disponible
load_dotenv()

RAW_EXTENSIONS = frozenset({
    '.3fr', '.arw', '.crw', '.cr2', '.cr3', '.dcr', '.dng', '.erf', '.fff',
    '.iiq', '.kdc', '.mef', '.mos', '.mrw', '.nef', '.nrw', '.orf',
    '.pef', '.raf', '.raw', '.rw2', '.rwl', '.sr2', '.srf', '.x3f',
})


class Config:
    # Configuración básica
    SECRET_KEY = os.getenv('SECRET_KEY', 'dev')
    
    # Configuración de la base de datos
    BASEDIR = os.path.abspath(os.path.dirname(__file__))
    SQLITE_DATABASE_OVERRIDE = os.getenv('ORGANIZANDOFOTOS_DB_PATH')
    SQLITE_DATABASE_PATH = (
        Path(os.path.expandvars(SQLITE_DATABASE_OVERRIDE)).expanduser().resolve()
        if SQLITE_DATABASE_OVERRIDE else Path(BASEDIR) / 'data' / 'multimedia.db'
    )
    SQLALCHEMY_DATABASE_URI = f"sqlite:///{SQLITE_DATABASE_PATH.as_posix()}"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    
    # Configuración de archivos
    # Permite analizar vídeos/fotos pesados sin abortar la petición (1 GB)
    MAX_CONTENT_LENGTH = 1024 * 1024 * 1024
    UPLOAD_FOLDER = os.path.join(BASEDIR, 'uploads')
    
    # Extensiones permitidas (movidas desde create_db.py)
    ALLOWED_EXTENSIONS = {
        'image': {
            '.jpg', '.jpeg', '.png', '.gif', '.bmp', '.tif', '.tiff', '.webp',
            '.heic', '.heif', '.avif', '.svg', *RAW_EXTENSIONS
        },
        'video': {'.mp4', '.avi', '.mov', '.wmv', '.flv', '.mkv'},
        'audio': {'.mp3', '.wav', '.ogg', '.aac', '.flac'}
    }

    VISUAL_HASH_VERSION = 1
    VISUAL_MAX_IMAGE_PIXELS = 40000000
    VISUAL_JOB_BATCH_SIZE = 25
    VISUAL_MAX_SELECTED_FILES = 1000
    VISUAL_SIMILARITY_THRESHOLDS = {
        'very_high': {'phash': 4, 'dhash': 4},
        'high': {'phash': 8, 'dhash': 8},
        'moderate': {'phash': 12, 'dhash': 12},
    }
    MULTIMEDIA_ALLOWED_ROOTS = [
        path.strip()
        for path in os.getenv('MULTIMEDIA_ALLOWED_ROOTS', '').split(os.pathsep)
        if path.strip()
    ]
    VISUAL_ANALYSIS_ENABLED = True
    MULTIMEDIA_EXIFTOOL = os.getenv('MULTIMEDIA_EXIFTOOL', r'C:\Herramientas\ExifTool\exiftool.exe')
    MULTIMEDIA_METADATA_BATCH_SIZE = 25
    MULTIMEDIA_METADATA_BATCH_TIMEOUT = 30
