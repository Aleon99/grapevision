"""HU016: el modelo que clasifica es el de la versión activa en la base."""

from fastapi.testclient import TestClient

import main
from helpers import FakeBoxes, FakeYoloModel, jpeg_bytes, mock_db_sequence

client = TestClient(main.app)


def _modelos_por_archivo(monkeypatch):
    """v1 siempre predice CAT 1 y v2 siempre CAT 2, para distinguir cuál se usó."""
    modelos = {
        "best_v1_20260713.pt": FakeYoloModel(FakeBoxes(conf=[0.9], cls=[0], xyxy=[[0, 0, 10, 10]])),
        "best_v2_20261205.pt": FakeYoloModel(FakeBoxes(conf=[0.9], cls=[1], xyxy=[[0, 0, 10, 10]])),
    }
    usados = []

    def obtener(archivo):
        usados.append(archivo)
        return modelos[archivo]

    monkeypatch.setattr(main, "YOLO_AVAILABLE", True)
    monkeypatch.setattr(main, "GCS_AVAILABLE", False)
    monkeypatch.setattr(main, "obtener_modelo", obtener)
    return usados


def test_la_prediccion_usa_el_archivo_de_la_version_activa(monkeypatch):
    """La clasificación usa el archivo de pesos de la versión activa y devuelve el nombre de esa versión."""
    usados = _modelos_por_archivo(monkeypatch)
    mock_db_sequence(monkeypatch, main, fetchone_side_effect=[
        {"id": 3, "nombre_version": "yolov8n-v2-20261205", "archivo_pesos": "best_v2_20261205.pt"},
    ])

    resultado = main.clasificar_imagen(jpeg_bytes())

    assert usados == ["best_v2_20261205.pt"]
    assert resultado["categoria_key"] == "cat2"
    assert resultado["modelo_version"] == "yolov8n-v2-20261205"


def test_cambiar_la_version_activa_cambia_el_modelo_que_clasifica(monkeypatch):
    """Tras activar otra versión (y vencer el caché), la misma imagen se clasifica con el otro modelo."""
    usados = _modelos_por_archivo(monkeypatch)
    mock_db_sequence(monkeypatch, main, fetchone_side_effect=[
        {"id": 1, "nombre_version": "yolov8n-v1-20260713", "archivo_pesos": "best_v1_20260713.pt"},
        {"id": 3, "nombre_version": "yolov8n-v2-20261205", "archivo_pesos": "best_v2_20261205.pt"},
    ])

    antes = main.clasificar_imagen(jpeg_bytes())
    main._cache_version["ts"] = 0.0
    despues = main.clasificar_imagen(jpeg_bytes())

    assert usados == ["best_v1_20260713.pt", "best_v2_20261205.pt"]
    assert antes["categoria_key"] == "cat1" and despues["categoria_key"] == "cat2"


def test_la_version_activa_se_lee_de_la_base_con_cache_corto(monkeypatch):
    """Dentro de la ventana de caché no se vuelve a consultar la base; al vencer, sí."""
    fake_cursor = mock_db_sequence(monkeypatch, main, fetchone_side_effect=[
        {"id": 1, "nombre_version": "v1", "archivo_pesos": "best_v1_20260713.pt"},
        {"id": 3, "nombre_version": "v2", "archivo_pesos": "best_v2_20261205.pt"},
    ])
    reloj = [1000.0]
    monkeypatch.setattr(main.time, "monotonic", lambda: reloj[0])

    assert main.version_activa()["nombre"] == "v1"
    reloj[0] += main.CACHE_VERSION_SEGUNDOS - 1
    assert main.version_activa()["nombre"] == "v1"
    assert fake_cursor.execute.call_count == 1

    reloj[0] += 2
    assert main.version_activa()["nombre"] == "v2"
    assert fake_cursor.execute.call_count == 2


def test_si_la_base_falla_se_mantiene_la_ultima_version_conocida(monkeypatch):
    """Un error al leer la base no cambia el modelo: se sigue usando la última versión activa conocida."""
    main._cache_version.update(valor={"id": 3, "nombre": "v2", "archivo": "best_v2_20261205.pt"}, ts=0.0)

    def sin_base():
        raise RuntimeError("sin conexión")

    monkeypatch.setattr(main, "get_db", sin_base)
    assert main.version_activa()["archivo"] == "best_v2_20261205.pt"


def test_si_el_archivo_del_modelo_activo_no_existe_la_prediccion_da_un_error_claro(monkeypatch):
    """Si el archivo de la versión activa no está en el servidor, /predict responde 503 con un mensaje claro."""
    monkeypatch.setattr(main, "YOLO_AVAILABLE", True)
    monkeypatch.setattr(main, "version_activa",
                        lambda: {"id": 9, "nombre": "fantasma", "archivo": "no_existe.pt"})

    resp = client.post("/predict", files={"file": ("uva.jpg", jpeg_bytes(), "image/jpeg")})

    assert resp.status_code == 503
    assert "no_existe.pt" in resp.json()["detail"]


def test_no_se_activa_una_version_sin_archivo_de_pesos(monkeypatch):
    """Activar una versión sin archivo de pesos devuelve 409 y no toca la versión activa."""
    fake_cursor = mock_db_sequence(monkeypatch, main, fetchone_side_effect=[
        {"id": 2, "nombre_version": "yolov8n-v2-prueba", "archivo_pesos": None},
    ])

    resp = client.post("/modelo/versiones/2/activar")

    assert resp.status_code == 409
    assert "La versión activa no cambió" in resp.json()["detail"]
    ejecutadas = [c[0][0] for c in fake_cursor.execute.call_args_list]
    assert not any("UPDATE" in sql for sql in ejecutadas)


def test_no_se_activa_una_version_cuyo_archivo_no_existe(monkeypatch):
    """Activar una versión que apunta a un .pt inexistente devuelve 409 y no toca la versión activa."""
    fake_cursor = mock_db_sequence(monkeypatch, main, fetchone_side_effect=[
        {"id": 4, "nombre_version": "yolov8n-v3", "archivo_pesos": "best_v3_inexistente.pt"},
    ])

    resp = client.post("/modelo/versiones/4/activar")

    assert resp.status_code == 409
    assert "best_v3_inexistente.pt" in resp.json()["detail"]
    ejecutadas = [c[0][0] for c in fake_cursor.execute.call_args_list]
    assert not any("UPDATE" in sql for sql in ejecutadas)


def test_activar_invalida_el_cache_de_esta_instancia(monkeypatch):
    """Tras activar, esta instancia vuelve a leer la versión activa en la siguiente predicción."""
    monkeypatch.setattr(main, "obtener_modelo", lambda archivo: object())
    main._cache_version.update(valor={"id": 1, "nombre": "v1", "archivo": "best_v1_20260713.pt"},
                               ts=main.time.monotonic())
    mock_db_sequence(monkeypatch, main, fetchone_side_effect=[
        {"id": 3, "nombre_version": "yolov8n-v2-20261205", "archivo_pesos": "best_v2_20261205.pt"},
    ])

    resp = client.post("/modelo/versiones/3/activar")

    assert resp.status_code == 200
    assert resp.json()["archivo_pesos"] == "best_v2_20261205.pt"
    assert main._cache_version["ts"] == 0.0


def test_registrar_una_version_con_un_archivo_inexistente_es_rechazado(monkeypatch):
    """No se puede registrar una versión que apunta a un archivo de pesos que no está en backend/modelos/."""
    resp = client.post("/modelo/versiones", json={
        "nombre_version": "x", "precision_pct": 1, "recall_pct": 1, "map50_pct": 1, "map50_95_pct": 1,
        "archivo_pesos": "../best.pt",
    })
    assert resp.status_code == 400


def test_la_clasificacion_guarda_la_version_del_modelo(monkeypatch):
    """Al guardar una clasificación se persiste la versión del modelo que la produjo."""
    fake_cursor = mock_db_sequence(monkeypatch, main, fetchone_side_effect=[{"id": 10}])

    resp = client.post("/clasificaciones", params={
        "lote_id": "L-1", "variedad": "Timpson", "categoria": "Categoría 1", "confianza": 0.9,
        "modelo_version": "yolov8n-v2-20261205",
    })

    assert resp.status_code == 201
    assert "yolov8n-v2-20261205" in fake_cursor.execute.call_args_list[-1][0][1]


def test_la_validacion_guarda_la_version_del_modelo_que_clasifico(monkeypatch):
    """La validación del supervisor copia la versión del modelo de la clasificación validada."""
    fake_cursor = mock_db_sequence(monkeypatch, main, fetchone_side_effect=[
        {"categoria": "Categoría 2", "confianza": 0.8, "lote_id": "L-1", "modelo_version": "yolov8n-v1-20260713"},
        None,
        {"id": 7},
    ])

    resp = client.post("/validaciones/feedback", json={"clasificacion_id": 5, "es_correcta": True})

    assert resp.status_code == 201
    sql, params = fake_cursor.execute.call_args_list[-1][0]
    assert "modelo_version" in sql and "yolov8n-v1-20260713" in params


def test_el_historial_incluye_la_version_del_modelo(monkeypatch):
    """El historial de revisión devuelve la versión del modelo de cada clasificación."""
    fake_cursor = mock_db_sequence(monkeypatch, main, fetchall_return=[])
    client.get("/clasificaciones/revision")
    assert "c.modelo_version" in fake_cursor.execute.call_args_list[-1][0][0]
