# GrapeVision - AGROEXPORT S.A.

Sistema de clasificación de uva de mesa con YOLOv8 (demo).
Stack: React 19 + Vite · FastAPI · PostgreSQL (Supabase) · Google Cloud Storage

---

## Correr localmente

### Backend
```bash
cd backend
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
# Docs: http://localhost:8000/docs
```

### Frontend
```bash
cd frontend
npm install
npm run dev
# App: http://localhost:5173
```

---

## Pruebas unitarias (backend)

```bash
cd backend
pip install -r requirements-dev.txt
pytest
```

Cubren la lógica de negocio sin depender de Supabase ni de una GPU:
- `tests/test_validacion.py`: formato/tamaño/integridad de la imagen subida
- `tests/test_clasificacion.py`: construcción del resultado (CAT1/CAT2/indeterminado) y clasificación con YOLO simulado y sin YOLO
- `tests/test_stats.py`: precisión preliminar y defectos del dashboard, con la base de datos simulada
- `tests/test_api.py`: endpoints con `TestClient` de FastAPI
- `tests/test_sprint1.py` a `tests/test_sprint4.py`: pruebas de aceptación por sprint, con al menos un test por historia de usuario. Para correr un solo sprint: `pytest tests/test_sprint1.py`

Sin `backend/.env` aparece el aviso "Error conectando a Supabase"; no afecta a las pruebas.

La salida usa `pytest-spec` (ver `pytest.ini`), que muestra cada test con su descripción.

---

## Despliegue

El backend no se compila: es una API en Python que se despliega como **contenedor Docker**. El artefacto de despliegue del backend es [`backend/Dockerfile`](backend/Dockerfile), que construye una imagen con Python 3.11, PyTorch CPU, las dependencias de `requirements.txt` y los modelos de `backend/modelos/`, y arranca la API con `uvicorn` en el puerto 8000.

El frontend sí se compila: `npm run build` genera en `frontend/dist/` los archivos estáticos que se publican en Vercel.

| Componente | Artefacto de despliegue | Cómo se genera |
|---|---|---|
| Backend (FastAPI + YOLO) | Imagen Docker | `backend/Dockerfile` |
| Frontend (React + Vite) | Build estático | `npm run build` → `frontend/dist/` |

### Backend con Docker (local)

```bash
cd backend
docker build -t grapevision-api .
docker run -p 8000:8000 --env-file .env grapevision-api
```

La API queda en http://localhost:8000 (documentación en `/docs`). El archivo `.env` contiene las credenciales de Supabase y Cloud Storage y no se incluye en el repositorio.

### Backend en Google Cloud Run (producción)

Se puede construir la imagen en la nube sin instalar Docker localmente:

```bash
cd backend
gcloud builds submit --tag gcr.io/<PROJECT_ID>/grapevision-api
gcloud run deploy grapevision-api \
  --image gcr.io/<PROJECT_ID>/grapevision-api \
  --port 8000 --allow-unauthenticated \
  --region <REGION>
```

Las variables de entorno del `.env` se configuran en el servicio de Cloud Run (`--set-env-vars` o desde la consola).

### Frontend en Vercel

```bash
cd frontend
npm install
npm run build      # genera frontend/dist/
```

En Vercel se importa la carpeta `frontend` y se configura la variable `VITE_API_URL` con la URL del backend en Cloud Run.

---

## Variables de entorno

| Variable    | Descripción                   | Default              |
|-------------|-------------------------------|----------------------|
| DATABASE_URL| Cadena de conexión PostgreSQL (Supabase) | (requerida) |
| JWT_SECRET  | Clave de firma de los tokens de login (Sprint 4) | valor de desarrollo, **cambiar en producción** |
| GCS_BUCKET  | Bucket de Cloud Storage para las imágenes | grapevision-502317-imagenes |
| VITE_API_URL| URL del backend desde React   | http://localhost:8000|

---

## Credenciales de demo

Se crean automáticamente la primera vez que se ejecuta `init_db()`:

| Usuario       | Contraseña        | Rol         |
|---------------|--------------------|-------------|
| `operario1`   | `Operario2026!`    | operario    |
| `supervisor1` | `Supervisor2026!`  | supervisor  |

Solo el rol `supervisor` puede exportar resultados (HU012) y registrar/activar versiones del modelo (HU016).

---

## Endpoints principales

| Método | Ruta                          | Descripción                                        |
|--------|-------------------------------|-----------------------------------------------------|
| POST   | /auth/login                   | Login, devuelve un JWT válido 24h                    |
| POST   | /lotes                        | Registrar nuevo lote                                 |
| GET    | /lotes                        | Listar lotes registrados                             |
| POST   | /predict                      | Clasificar imagen                                    |
| POST   | /clasificaciones              | Guardar resultado                                    |
| GET    | /clasificaciones              | Listar historial                                     |
| GET    | /clasificaciones/stats        | Estadísticas CAT1/CAT2 y defectos (HU009)            |
| GET    | /clasificaciones/revision     | Historial filtrable por estado/lote/fecha (HU010)    |
| GET    | /clasificaciones/exportar     | Exportar a Excel con filtros (HU012, solo supervisor) |
| POST   | /validaciones/feedback        | Registrar validación del supervisor (HU013/HU015, solo supervisor) |
| GET    | /validaciones/stats           | Precisión preliminar global (HU014)                  |
| GET    | /validaciones/stats/avanzado  | Precisión preliminar filtrable por campaña/lote/periodo (HU011) |
| GET/POST | /modelo/versiones           | Listar / registrar versiones candidatas del modelo (HU016, registrar solo supervisor) |
| POST   | /modelo/versiones/{id}/activar| Activar una versión (también sirve como reversión, solo supervisor) |
| GET    | /health                       | Health check                                         |
| GET    | /docs                         | Swagger UI automático                                |
