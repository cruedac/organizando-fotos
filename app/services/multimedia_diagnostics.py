"""Small, bounded diagnostics for jobs and extractor warnings."""
import re


def describe_error(exc, phase):
    original = getattr(exc, 'orig', None) or exc
    message = ' '.join(str(original).split())[:1000]
    message = re.sub(r'(?:\w+://|[A-Za-z]:[\\/]|\\\\)[^\s]*.*', '[ruta omitida]', message)
    if 'parameters:' in message.lower():
        message = message[:message.lower().index('parameters:')].rstrip()
    return {
        'exception': type(original).__name__, 'message': message[:400], 'phase': phase,
        'sqlite_code': getattr(original, 'sqlite_errorcode', None),
        'sqlite_name': getattr(original, 'sqlite_errorname', None),
    }


def classify_warning(value):
    text = str(value).casefold()
    for words, label in (
        (('truncated', 'unexpected end', 'short read'), 'lectura parcial'),
        (('corrupt', 'invalid', 'bad offset'), 'estructura o etiqueta incompatible'),
        (('decode', 'unsupported', 'unrecognized'), 'formato o decodificación'),
        (('minor',), 'aviso menor'),
    ):
        for word in words:
            if word in text:
                return label, word
    return 'otro aviso', None
