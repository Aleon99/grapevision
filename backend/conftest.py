import os
import sys

sys.path.insert(0, os.path.dirname(__file__))

import pytest


@pytest.fixture(autouse=True)
def _default_auth_override():
    """Simula un supervisor autenticado; los tests de permisos lo sobreescriben."""
    import main
    main.app.dependency_overrides[main.get_current_user] = lambda: {"username": "supervisor_test", "rol": "supervisor"}
    yield
    main.app.dependency_overrides.pop(main.get_current_user, None)


@pytest.fixture(autouse=True)
def _limpiar_cache_version():
    """Cada test empieza sin versión activa en caché."""
    import main
    main._cache_version.update(valor=None, ts=0.0)
    yield
