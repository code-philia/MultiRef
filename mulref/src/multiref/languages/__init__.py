"""Per-language extraction of step units.  Language modules are imported on demand, so that a language whose parser is not
installed only matters when a target in that language is processed."""
import importlib

LANGUAGES = ("python", "go", "java")


def _module(language):
    if language not in LANGUAGES:
        raise ValueError("unsupported language %r" % language)
    return importlib.import_module("." + language, __name__)


def extract(language, root, **options):
    """Workspace (files, declarations, step units) of the historical tests below ``root``."""
    return _module(language).extract(root, **options)


def read_files(language, root):
    """{path: text} of the test files of the workspace below ``root``."""
    return _module(language).read_files(root)


def function_context(language, files, spans, **options):
    """{path: set of lines}: context lines (package line, imports, class frame) for functions given as
    (path, first line, last line); ``files`` is the result of ``read_files``."""
    return _module(language).function_context(files, spans, **options)
