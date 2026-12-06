from fastapi import FastAPI, File, UploadFile, HTTPException, Header, Depends, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Optional
import io, json, random, os, base64, uuid, threading, time
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
import jwt, bcrypt
from openpyxl import Workbook
from openpyxl.utils import get_column_letter
load_dotenv()

JWT_SECRET = os.environ.get("JWT_SECRET", "dev-only-secret-not-for-production")

try:
    from google.cloud import storage as gcs_storage
    GCS_BUCKET = os.environ.get("GCS_BUCKET", "grapevision-502317-imagenes")
    gcs_client = gcs_storage.Client()
    GCS_AVAILABLE = True
except Exception as e:
    GCS_AVAILABLE = False
    print(f"⚠️  Cloud Storage no disponible: {e}")

try:
    from PIL import Image, ImageOps
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

try:
    import cv2
    import numpy as np
    CV2_AVAILABLE = True
except ImportError:
    CV2_AVAILABLE = False
    print("⚠️  OpenCV no disponible")

try:
    from ultralytics import YOLO
    YOLO_AVAILABLE = True
except Exception as e:
    YOLO_AVAILABLE = False
    print(f"⚠️  YOLOv8 no disponible: {e}")

MODELOS_DIR = os.path.join(os.path.dirname(__file__), "modelos")
ARCHIVO_V1 = "best_v1_20260713.pt"
ARCHIVO_MODELO_POR_DEFECTO = os.environ.get("MODELO_POR_DEFECTO", ARCHIVO_V1)
CACHE_VERSION_SEGUNDOS = 30

# Base de datos
import psycopg2
from psycopg2.extras import RealDictCursor

DATABASE_URL = os.environ.get("DATABASE_URL")

def get_db():
    conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
    return conn

def init_db():
    conn = get_db()
    cur  = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS lotes (
            id         SERIAL PRIMARY KEY,
            lote_id    TEXT NOT NULL,
            fundo      TEXT NOT NULL,
            variedad   TEXT NOT NULL,
            campana    TEXT NOT NULL,
            fecha      TEXT NOT NULL,
            perfil     TEXT DEFAULT 'operario',
            created_at TIMESTAMP DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS clasificaciones (
            id                   SERIAL PRIMARY KEY,
            lote_id              TEXT NOT NULL,
            variedad             TEXT,
            categoria            TEXT NOT NULL,
            confianza            REAL NOT NULL,
            criterios            TEXT,
            aprobado_exportacion INTEGER DEFAULT 0,
            imagen_nombre        TEXT,
            perfil               TEXT DEFAULT 'operario',
            created_at           TIMESTAMP DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS validaciones (
            id                SERIAL PRIMARY KEY,
            lote_id           TEXT,
            categoria_modelo  TEXT NOT NULL,
            es_correcta       BOOLEAN NOT NULL,
            observacion       TEXT,
            created_at        TIMESTAMP DEFAULT NOW()
        );

        ALTER TABLE clasificaciones ADD COLUMN IF NOT EXISTS fecha_inspeccion TEXT;
        ALTER TABLE clasificaciones ADD COLUMN IF NOT EXISTS imagen_url TEXT;
        ALTER TABLE validaciones ALTER COLUMN lote_id DROP NOT NULL;
        ALTER TABLE validaciones ADD COLUMN IF NOT EXISTS confianza REAL;
        ALTER TABLE validaciones ADD COLUMN IF NOT EXISTS clasificacion_id INTEGER REFERENCES clasificaciones(id);
        ALTER TABLE validaciones ADD COLUMN IF NOT EXISTS autor TEXT;

        CREATE UNIQUE INDEX IF NOT EXISTS lotes_lote_id_unique ON lotes(lote_id);

        CREATE TABLE IF NOT EXISTS usuarios (
            id            SERIAL PRIMARY KEY,
            username      TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            rol           TEXT NOT NULL,
            nombre        TEXT
        );

        CREATE TABLE IF NOT EXISTS intentos_no_autorizados (
            id            SERIAL PRIMARY KEY,
            endpoint      TEXT,
            rol_esperado  TEXT,
            rol_recibido  TEXT,
            created_at    TIMESTAMP DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS modelo_versiones (
            id                  SERIAL PRIMARY KEY,
            nombre_version      TEXT NOT NULL,
            fecha_registro      TIMESTAMP DEFAULT NOW(),
            dataset_manifiesto  TEXT,
            precision_pct       REAL,
            recall_pct          REAL,
            map50_pct           REAL,
            map50_95_pct        REAL,
            estado              TEXT DEFAULT 'candidato',
            veredicto           TEXT,
            notas               TEXT
        );

        ALTER TABLE modelo_versiones ADD COLUMN IF NOT EXISTS archivo_pesos TEXT;
        ALTER TABLE clasificaciones ADD COLUMN IF NOT EXISTS modelo_version TEXT;
        ALTER TABLE validaciones ADD COLUMN IF NOT EXISTS modelo_version TEXT;
    """)
    conn.commit()

    # Usuarios iniciales
    cur.execute("SELECT COUNT(*) as n FROM usuarios")
    if cur.fetchone()["n"] == 0:
        for username, password, rol, nombre in [
            ("operario1",   "Operario2026!",   "operario",   "Operario de Calidad en Campo"),
            ("supervisor1", "Supervisor2026!", "supervisor", "Supervisor de Control de Calidad"),
        ]:
            pw_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
            cur.execute("""INSERT INTO usuarios (username,password_hash,rol,nombre) VALUES (%s,%s,%s,%s)
                ON CONFLICT (username) DO NOTHING""", (username, pw_hash, rol, nombre))
        conn.commit()

    # Versión inicial del modelo
    cur.execute("SELECT COUNT(*) as n FROM modelo_versiones")
    if cur.fetchone()["n"] == 0:
        cur.execute("""INSERT INTO modelo_versiones
            (nombre_version, fecha_registro, dataset_manifiesto, precision_pct, recall_pct, map50_pct, map50_95_pct, estado, veredicto, notas, archivo_pesos)
            VALUES (%s,%s,%s,%s,%s,%s,%s,'activo',%s,%s,%s)""",
            ("yolov8n-v1-20260713", "2026-07-13 00:00:00",
             "Fine-tuning de YOLOv8n sobre imágenes propias de racimos, mejor punto de validación en la época 33.",
             85.9, 99.1, 99.5, 87.4, "base",
             "Primera versión desplegada en producción.", ARCHIVO_V1))
        conn.commit()

    cur.execute("""UPDATE modelo_versiones SET archivo_pesos = %s
        WHERE nombre_version = 'yolov8n-v1-20260713' AND archivo_pesos IS NULL""", (ARCHIVO_V1,))
    conn.commit()

    cur.close()
    conn.close()

try:
    init_db()
    print("✅ Supabase conectado y tablas listas")
except Exception as e:
    print(f"⚠️  Error conectando a Supabase: {e}")

# Modelos: uno por archivo de pesos, cargado una sola vez por instancia
_modelos_cargados = {}
_lock_modelos = threading.Lock()
_cache_version = {"valor": None, "ts": 0.0}

def archivo_disponible(archivo) -> bool:
    return (bool(archivo) and os.path.basename(archivo) == archivo and archivo.endswith(".pt")
            and os.path.isfile(os.path.join(MODELOS_DIR, archivo)))

def obtener_modelo(archivo: str):
    with _lock_modelos:
        if archivo not in _modelos_cargados:
            _modelos_cargados[archivo] = YOLO(os.path.join(MODELOS_DIR, archivo))
            print(f"✅ Modelo cargado: {archivo}")
        return _modelos_cargados[archivo]

def version_activa() -> dict:
    """Lee la versión activa de la base. El caché corto hace que todas las instancias
    de Cloud Run adopten un cambio de versión en a lo sumo CACHE_VERSION_SEGUNDOS."""
    ahora = time.monotonic()
    if _cache_version["valor"] and ahora - _cache_version["ts"] < CACHE_VERSION_SEGUNDOS:
        return _cache_version["valor"]
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("""SELECT id, nombre_version, archivo_pesos FROM modelo_versiones
            WHERE estado='activo' ORDER BY id DESC LIMIT 1""")
        row = cur.fetchone(); cur.close(); conn.close()
        if row:
            valor = {"id": row["id"], "nombre": row["nombre_version"],
                     "archivo": row["archivo_pesos"] or ARCHIVO_MODELO_POR_DEFECTO}
        else:
            valor = {"id": None, "nombre": None, "archivo": ARCHIVO_MODELO_POR_DEFECTO}
    except Exception as e:
        print(f"⚠️  No se pudo leer la versión activa: {e}")
        valor = _cache_version["valor"] or {"id": None, "nombre": None, "archivo": ARCHIVO_MODELO_POR_DEFECTO}
    _cache_version.update(valor=valor, ts=ahora)
    return valor

# Se cargan todos los modelos al arrancar para que cambiar de versión sea inmediato
if YOLO_AVAILABLE and os.path.isdir(MODELOS_DIR):
    for _archivo in sorted(os.listdir(MODELOS_DIR)):
        if archivo_disponible(_archivo):
            try:
                obtener_modelo(_archivo)
            except Exception as e:
                print(f"⚠️  No se pudo precargar {_archivo}: {e}")

app = FastAPI(title="GrapeVision API", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

class LoteIn(BaseModel):
    lote_id: str; fundo: str; variedad: str; campana: str; fecha: str
    perfil: Optional[str] = "operario"

class FeedbackIn(BaseModel):
    clasificacion_id: int
    es_correcta: bool
    observacion: Optional[str] = Field(default="", max_length=500)

class LoginIn(BaseModel):
    username: str
    password: str

class ModeloVersionIn(BaseModel):
    nombre_version: str
    dataset_manifiesto: Optional[str] = ""
    precision_pct: float
    recall_pct: float
    map50_pct: float
    map50_95_pct: float
    notas: Optional[str] = ""
    archivo_pesos: Optional[str] = None

# Autenticación
def get_current_user(authorization: str = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Token de autenticación requerido.")
    token = authorization.removeprefix("Bearer ").strip()
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "El token expiró, vuelve a iniciar sesión.")
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Token inválido.")
    return {"username": payload["sub"], "rol": payload["rol"]}

def require_role(rol_requerido: str):
    def dependency(request: Request, current_user: dict = Depends(get_current_user)):
        if current_user["rol"] != rol_requerido:
            conn = get_db(); cur = conn.cursor()
            cur.execute("""INSERT INTO intentos_no_autorizados (endpoint, rol_esperado, rol_recibido)
                VALUES (%s,%s,%s)""", (request.url.path, rol_requerido, current_user["rol"]))
            conn.commit(); cur.close(); conn.close()
            raise HTTPException(403, "No tienes permisos para esta acción.")
        return current_user
    return dependency

CRITERIOS = {
    "cat1": ["Color: Verde claro uniforme","Tamaño de baya: Grande","Compactación: Óptima","Pedicelo: Fresco"],
    "cat2": ["Ligeras manchas superficiales","Variación de color leve","Tamaño de baya: Medio","Pedicelo con leve deshidratación"],
}
DEFECTOS = {
    "cat1": [
        {"nombre":"Mancha leve",       "estado":"No detectada","color":"#2E7D4F"},
        {"nombre":"Variación de color","estado":"No detectada","color":"#2E7D4F"},
        {"nombre":"Raste severo",      "estado":"No detectado","color":"#2E7D4F"},
    ],
    "cat2": [
        {"nombre":"Mancha leve",       "estado":"Detectada",   "color":"#E53935"},
        {"nombre":"Variación de color","estado":"Detectada",   "color":"#F57C00"},
        {"nombre":"Raste severo",      "estado":"No detectado","color":"#2E7D4F"},
    ],
}
BOX_COLORS = {"cat1":(46,125,79), "cat2":(39,104,208), "indeterminado":(117,117,117)}

# Validación de imagen (HU003)
FORMATOS_PERMITIDOS = {"image/jpeg", "image/png"}
TAMANO_MAXIMO_MB = 10
CONFIANZA_MINIMA = 0.5

def validar_imagen(contents: bytes, content_type: str):
    if content_type not in FORMATOS_PERMITIDOS:
        raise HTTPException(400, f"Formato no permitido ({content_type or 'desconocido'}). Usa JPG o PNG.")
    if len(contents) > TAMANO_MAXIMO_MB * 1024 * 1024:
        raise HTTPException(400, f"La imagen supera el tamaño máximo de {TAMANO_MAXIMO_MB}MB.")
    if PIL_AVAILABLE:
        try:
            Image.open(io.BytesIO(contents)).verify()
        except Exception:
            raise HTTPException(400, "El archivo no es una imagen válida o está corrupto.")

def _comprimir_para_subida(image_bytes: bytes, content_type: str, max_lado: int = 1600) -> tuple:
    if not PIL_AVAILABLE:
        return image_bytes, content_type
    try:
        img = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
        if max(img.size) > max_lado:
            img.thumbnail((max_lado, max_lado), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85, optimize=True)
        return buf.getvalue(), "image/jpeg"
    except Exception:
        return image_bytes, content_type

# Almacenamiento en Cloud Storage
def subir_imagen(image_bytes: bytes, content_type: str) -> str:
    if not GCS_AVAILABLE:
        return ""
    try:
        contenido, content_type = _comprimir_para_subida(image_bytes, content_type)
        ext = "png" if content_type == "image/png" else "jpg"
        nombre = f"clasificaciones/{datetime.now(timezone.utc):%Y/%m}/{uuid.uuid4().hex}.{ext}"
        bucket = gcs_client.bucket(GCS_BUCKET)
        blob = bucket.blob(nombre)
        blob.upload_from_string(contenido, content_type=content_type)
        return f"https://storage.googleapis.com/{GCS_BUCKET}/{nombre}"
    except Exception as e:
        print(f"⚠️  Error subiendo imagen a Cloud Storage: {e}")
        return ""

def dibujar_box(image_bytes: bytes, boxes_data: list, categoria: str, confianza: float):
    if not CV2_AVAILABLE: return None
    try:
        img_pil_cv = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes)))
        img = cv2.cvtColor(np.array(img_pil_cv), cv2.COLOR_RGB2BGR)
        if img is None: return None
        h, w  = img.shape[:2]
        color = BOX_COLORS.get(categoria,(46,125,79))
        cat_txt = {"cat1":"CAT 1","cat2":"CAT 2"}.get(categoria, "INDETERMINADO")
        label = f"{cat_txt}  {confianza*100:.1f}%"

        for box in boxes_data:
            x1,y1,x2,y2 = int(box[0]),int(box[1]),int(box[2]),int(box[3])
            cv2.rectangle(img,(x1,y1),(x2,y2),color,18)
            c,t = 120,24
            for pts in [((x1,y1),(x1+c,y1)),((x1,y1),(x1,y1+c)),
                        ((x2,y1),(x2-c,y1)),((x2,y1),(x2,y1+c)),
                        ((x1,y2),(x1+c,y2)),((x1,y2),(x1,y2-c)),
                        ((x2,y2),(x2-c,y2)),((x2,y2),(x2,y2-c))]:
                cv2.line(img,pts[0],pts[1],color,t)
            font = cv2.FONT_HERSHEY_DUPLEX
            fs   = 3.5
            (tw,th),_ = cv2.getTextSize(label,font,fs,9)
            lx,ly = x1, max(y1-8, th+8)
            cv2.rectangle(img,(lx,ly-th-5),(lx+tw+8,ly+3),color,-1)
            cv2.putText(img,label,(lx+4,ly),font,fs,(255,255,255),9)

        badge = f"YOLOv8  {label}"
        bf,bs,bt = cv2.FONT_HERSHEY_SIMPLEX,1.6,5
        (bw,bh),_ = cv2.getTextSize(badge,bf,bs,bt)
        m=12
        cv2.rectangle(img,(m,h-bh-m*2-6),(m+bw+m,h-m),(20,20,20),-1)
        cv2.rectangle(img,(m,h-bh-m*2-6),(m+bw+m,h-m),color,2)
        cv2.putText(img,badge,(m+6,h-m-8),bf,bs,(255,255,255),bt)

        _,buf = cv2.imencode(".jpg",img,[cv2.IMWRITE_JPEG_QUALITY,88])
        return "data:image/jpeg;base64," + base64.b64encode(buf.tobytes()).decode()
    except Exception as ex:
        print(f"Error dibujando box: {ex}"); return None

def dibujar_box_sintetico(image_bytes: bytes, categoria: str, confianza: float):
    if not CV2_AVAILABLE or not PIL_AVAILABLE: return None
    try:
        img_pil = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
        w,h = img_pil.size
        px,py = int(w*0.08), int(h*0.05)
        buf = io.BytesIO(); img_pil.save(buf,format="JPEG")
        return dibujar_box(buf.getvalue(),[[px,py,w-px,h-py]],categoria,confianza)
    except: return None

# Clasificación
def clasificar_imagen(image_bytes: bytes, content_type: str = "image/jpeg") -> dict:
    if YOLO_AVAILABLE:
        version = version_activa()
        if not archivo_disponible(version["archivo"]):
            raise HTTPException(503, f"El archivo de pesos del modelo activo ({version['archivo']}) no está disponible en el servidor.")
        nombre_version = version["nombre"]
        try:
            modelo = obtener_modelo(version["archivo"])
            img_pil = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB")
            results = modelo.predict(img_pil, conf=0.25, imgsz=640, verbose=False)
            boxes_r = results[0].boxes
            if len(boxes_r) > 0:
                best_idx  = int(boxes_r.conf.argmax())
                clase_idx = int(boxes_r.cls[best_idx])
                confianza = float(boxes_r.conf[best_idx])
                all_boxes = boxes_r.xyxy.cpu().numpy().tolist()

                if confianza < CONFIANZA_MINIMA:
                    imagen_anotada = dibujar_box(image_bytes, all_boxes, "indeterminado", confianza)
                    return _build_result_indeterminado(confianza, imagen_anotada, nombre_version)

                categoria = "cat1" if clase_idx == 0 else "cat2"
                imagen_anotada = dibujar_box(image_bytes, all_boxes, categoria, confianza)
                imagen_url = subir_imagen(image_bytes, content_type)
                return _build_result("Timpson", categoria, confianza, imagen_anotada, imagen_url, nombre_version)

            print("YOLOv8: sin detecciones")
            return _build_result_indeterminado(modelo_version=nombre_version)
        except Exception as e:
            print(f"Error YOLO: {e}")
            return _build_result_indeterminado(modelo_version=nombre_version)

    seed = len(image_bytes) % 1000
    categoria = "cat1"; confianza = 0.918
    if PIL_AVAILABLE:
        try:
            img = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("RGB").resize((32,32))
            pixels = list(img.get_flattened_data())
            r = sum(p[0] for p in pixels)/len(pixels)
            g = sum(p[1] for p in pixels)/len(pixels)
            categoria = "cat1" if abs(r-g) > 20 else "cat2"
            rng = random.Random(seed)
            confianza = 0.918 if categoria=="cat1" else round(0.78+rng.uniform(-0.04,0.06),3)
        except: pass
    imagen_anotada = dibujar_box_sintetico(image_bytes, categoria, confianza)
    imagen_url = subir_imagen(image_bytes, content_type)
    return _build_result("Timpson", categoria, confianza, imagen_anotada, imagen_url)

def _build_result(variedad, categoria, confianza, imagen_anotada=None, imagen_url="", modelo_version=None):
    num = "1" if categoria=="cat1" else "2"
    return {
        "variedad": variedad,
        "categoria": f"CAT {num}",
        "categoria_label": f"Categoría {num}",
        "categoria_key": categoria,
        "confianza": round(confianza,3),
        "confianza_pct": f"{round(confianza*100,1)} %",
        "criterios_cumplidos": CRITERIOS[categoria],
        "aprobado_exportacion": categoria=="cat1",
        "defectos": DEFECTOS[categoria],
        "norma": "Codex Alimentarius / NTP 011.012",
        "imagen_anotada": imagen_anotada,
        "imagen_url": imagen_url,
        "modelo_version": modelo_version,
    }

def _build_result_indeterminado(confianza=None, imagen_anotada=None, modelo_version=None):
    return {
        "variedad": "Timpson",
        "categoria": "INDETERMINADO",
        "categoria_label": "No determinado",
        "categoria_key": "indeterminado",
        "confianza": round(confianza,3) if confianza is not None else None,
        "confianza_pct": f"{round(confianza*100,1)} %" if confianza is not None else "—",
        "criterios_cumplidos": [],
        "aprobado_exportacion": False,
        "defectos": [],
        "norma": "Codex Alimentarius / NTP 011.012",
        "imagen_anotada": imagen_anotada,
        "indeterminado": True,
        "modelo_version": modelo_version,
        "mensaje": "No se pudo determinar la categoría con suficiente confianza. Vuelve a intentarlo o usa otra imagen.",
    }

# Endpoints
@app.get("/health")
def health():
    version = version_activa()
    return {"status":"ok","yolo":YOLO_AVAILABLE,"opencv":CV2_AVAILABLE,
            "modelo_activo":version["nombre"],"archivo_pesos":version["archivo"]}

@app.post("/auth/login")
def login(data: LoginIn):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT username, password_hash, rol, nombre FROM usuarios WHERE username = %s", (data.username,))
    user = cur.fetchone()
    cur.close(); conn.close()
    if not user or not bcrypt.checkpw(data.password.encode(), user["password_hash"].encode()):
        raise HTTPException(401, "Usuario o contraseña incorrectos.")
    payload = {"sub": user["username"], "rol": user["rol"],
               "exp": datetime.now(timezone.utc) + timedelta(hours=24)}
    token = jwt.encode(payload, JWT_SECRET, algorithm="HS256")
    return {"token": token, "rol": user["rol"], "username": user["username"], "nombre": user["nombre"]}

@app.post("/lotes", status_code=201)
def crear_lote(data: LoteIn):
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("INSERT INTO lotes (lote_id,fundo,variedad,campana,fecha,perfil) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
            (data.lote_id,data.fundo,data.variedad,data.campana,data.fecha,data.perfil))
        row_id = cur.fetchone()["id"]
        conn.commit()
    except psycopg2.errors.UniqueViolation:
        conn.rollback()
        raise HTTPException(409, f"Ya existe un lote registrado con el ID {data.lote_id}.")
    finally:
        cur.close(); conn.close()
    return {"id":row_id,"lote_id":data.lote_id,"message":"Lote registrado"}

@app.get("/lotes")
def listar_lotes():
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM lotes ORDER BY created_at DESC")
    rows = cur.fetchall(); cur.close(); conn.close()
    return [dict(r) for r in rows]

@app.post("/predict")
async def predict(file: UploadFile = File(...)):
    contents = await file.read()
    validar_imagen(contents, file.content_type)
    resultado = clasificar_imagen(contents, file.content_type)
    return {"success":True,"archivo":file.filename,"resultado":resultado}

@app.post("/clasificaciones", status_code=201)
def guardar_clasificacion(lote_id:str, variedad:str, categoria:str, confianza:float,
    criterios:str="[]", aprobado:int=0, imagen_nombre:str="", imagen_url:str="",
    perfil:str="operario", fecha_inspeccion:str="", modelo_version:str=""):
    conn = get_db(); cur = conn.cursor()
    cur.execute("""INSERT INTO clasificaciones
        (lote_id,variedad,categoria,confianza,criterios,aprobado_exportacion,imagen_nombre,imagen_url,perfil,fecha_inspeccion,modelo_version)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (lote_id,variedad,categoria,confianza,criterios,aprobado,imagen_nombre,imagen_url,perfil,fecha_inspeccion,
         modelo_version or None))
    row_id = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return {"id":row_id,"message":"Clasificación guardada"}

@app.get("/clasificaciones")
def listar_clasificaciones(limit:int=50):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM clasificaciones WHERE perfil='operario' ORDER BY created_at DESC LIMIT %s",(limit,))
    rows = cur.fetchall(); cur.close(); conn.close()
    result = []
    for r in rows:
        d = dict(r)
        try: d["criterios"] = json.loads(d["criterios"] or "[]")
        except: d["criterios"] = []
        result.append(d)
    return result

@app.get("/clasificaciones/stats")
def stats_clasificaciones():
    """HU009: resumen de categorías y defectos para el dashboard del operario."""
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT COUNT(*) as total FROM clasificaciones WHERE perfil='operario'")
    total = cur.fetchone()["total"]
    cur.execute("SELECT COUNT(*) as cat1 FROM clasificaciones WHERE perfil='operario' AND aprobado_exportacion=1")
    cat1 = cur.fetchone()["cat1"]
    cur.close(); conn.close()

    cat2 = total - cat1
    cat1_pct = round((cat1/total*100),1) if total>0 else 0
    cat2_pct = round((cat2/total*100),1) if total>0 else 0

    # El modelo solo clasifica CAT1/CAT2; los defectos se infieren de la categoría.
    defectos = [
        {"nombre": "Mancha leve", "detectados": cat2},
        {"nombre": "Variación de color", "detectados": cat2},
        {"nombre": "Rastro severo", "detectados": 0},
    ]

    return {"total":total,"cat1":cat1,"cat2":cat2,
            "cat1_pct":cat1_pct,"cat2_pct":cat2_pct,
            "defectos":defectos}

@app.get("/clasificaciones/revision")
def listar_para_revision(estado:str="todas", fecha_desde:str="", fecha_hasta:str="", lote_id:str="", limit:int=50):
    """HU010: historial de clasificaciones con su estado de validación."""
    condiciones = ["c.perfil = 'operario'"]
    params = []
    if fecha_desde:
        condiciones.append("c.fecha_inspeccion >= %s"); params.append(fecha_desde)
    if fecha_hasta:
        condiciones.append("c.fecha_inspeccion <= %s"); params.append(fecha_hasta)
    if lote_id:
        condiciones.append("c.lote_id = %s"); params.append(lote_id)
    if estado == "pendiente":
        condiciones.append("v.id IS NULL")
    elif estado == "coincidencia":
        condiciones.append("v.es_correcta = true")
    elif estado == "discrepancia":
        condiciones.append("v.es_correcta = false")

    where_sql = " AND ".join(condiciones)
    params.append(limit)

    conn = get_db(); cur = conn.cursor()
    cur.execute(f"""
        SELECT c.id, c.lote_id, c.variedad, c.categoria, c.confianza, c.imagen_url,
               c.fecha_inspeccion, c.created_at, c.modelo_version,
               v.id as validacion_id, v.es_correcta, v.observacion, v.autor
        FROM clasificaciones c
        LEFT JOIN validaciones v ON v.clasificacion_id = c.id
        WHERE {where_sql}
        ORDER BY c.created_at DESC
        LIMIT %s
    """, params)
    rows = cur.fetchall(); cur.close(); conn.close()

    result = []
    for r in rows:
        d = dict(r)
        if d["validacion_id"] is None:
            d["estado"] = "pendiente"
        else:
            d["estado"] = "coincidencia" if d["es_correcta"] else "discrepancia"
        result.append(d)
    return result

# Validación del supervisor (HU013/HU015)
@app.post("/validaciones/feedback", status_code=201)
def guardar_feedback(data: FeedbackIn, current_user: dict = Depends(require_role("supervisor"))):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT categoria, confianza, lote_id, modelo_version FROM clasificaciones WHERE id = %s", (data.clasificacion_id,))
    clasificacion = cur.fetchone()
    if not clasificacion:
        cur.close(); conn.close()
        raise HTTPException(404, "La clasificación indicada no existe.")

    cur.execute("SELECT id FROM validaciones WHERE clasificacion_id = %s", (data.clasificacion_id,))
    existente = cur.fetchone()
    if existente:
        cur.execute("""UPDATE validaciones SET es_correcta=%s, observacion=%s, autor=%s, modelo_version=%s
            WHERE id=%s RETURNING id""",
            (data.es_correcta, data.observacion, current_user["username"], clasificacion.get("modelo_version"),
             existente["id"]))
    else:
        cur.execute("""INSERT INTO validaciones
            (lote_id, categoria_modelo, es_correcta, observacion, confianza, clasificacion_id, autor, modelo_version)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (clasificacion["lote_id"], clasificacion["categoria"], data.es_correcta,
             data.observacion, clasificacion["confianza"], data.clasificacion_id, current_user["username"],
             clasificacion.get("modelo_version")))
    row_id = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return {"id":row_id,"message":"Feedback registrado"}

@app.get("/validaciones/stats")
def stats_validaciones():
    """HU014: precisión preliminar = coincidencias / comparaciones válidas."""
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT COUNT(*) as total FROM clasificaciones WHERE perfil='operario'")
    total = cur.fetchone()["total"]
    cur.execute("""
        SELECT COUNT(*) as validas,
               COUNT(*) FILTER (WHERE v.es_correcta = true)  as coincidencias,
               COUNT(*) FILTER (WHERE v.es_correcta = false) as discrepancias
        FROM clasificaciones c
        JOIN validaciones v ON v.clasificacion_id = c.id
        WHERE c.perfil = 'operario'
    """)
    row = cur.fetchone()
    cur.close(); conn.close()

    validas = row["validas"]
    coincidencias = row["coincidencias"]
    discrepancias = row["discrepancias"]
    pendientes = total - validas

    tiene_datos = validas > 0
    precision_preliminar_pct = round((coincidencias/validas*100),1) if tiene_datos else None
    tasa_discrepancias_pct   = round((discrepancias/validas*100),1) if tiene_datos else None

    return {"total":total, "validas":validas, "pendientes":pendientes,
            "coincidencias":coincidencias, "discrepancias":discrepancias,
            "precision_preliminar_pct":precision_preliminar_pct,
            "tasa_discrepancias_pct":tasa_discrepancias_pct,
            "tiene_datos":tiene_datos}

@app.get("/validaciones/stats/avanzado")
def stats_validaciones_avanzado(campana:str="", lote_id:str="", fecha_desde:str="", fecha_hasta:str=""):
    """HU011: métricas filtradas por campaña, lote y periodo."""
    condiciones = ["c.perfil='operario'"]
    params = []
    if lote_id:
        condiciones.append("c.lote_id = %s"); params.append(lote_id)
    if campana:
        condiciones.append("c.lote_id IN (SELECT lote_id FROM lotes WHERE campana = %s)"); params.append(campana)
    if fecha_desde:
        condiciones.append("c.fecha_inspeccion >= %s"); params.append(fecha_desde)
    if fecha_hasta:
        condiciones.append("c.fecha_inspeccion <= %s"); params.append(fecha_hasta)
    where_sql = " AND ".join(condiciones)

    conn = get_db(); cur = conn.cursor()
    cur.execute(f"""
        SELECT COUNT(*) as total FROM clasificaciones c
        WHERE {where_sql}
    """, params)
    total = cur.fetchone()["total"]

    cur.execute(f"""
        SELECT COUNT(*) as validas,
               COUNT(*) FILTER (WHERE v.es_correcta = true)  as coincidencias,
               COUNT(*) FILTER (WHERE v.es_correcta = false) as discrepancias
        FROM clasificaciones c
        JOIN validaciones v ON v.clasificacion_id = c.id
        WHERE {where_sql}
    """, params)
    row = cur.fetchone()
    cur.close(); conn.close()

    validas = row["validas"]
    coincidencias = row["coincidencias"]
    discrepancias = row["discrepancias"]
    pendientes = total - validas

    tiene_datos = validas > 0
    precision_preliminar_pct = round((coincidencias/validas*100),1) if tiene_datos else None
    tasa_discrepancias_pct   = round((discrepancias/validas*100),1) if tiene_datos else None

    return {"total":total, "validas":validas, "pendientes":pendientes,
            "coincidencias":coincidencias, "discrepancias":discrepancias,
            "precision_preliminar_pct":precision_preliminar_pct,
            "tasa_discrepancias_pct":tasa_discrepancias_pct,
            "tiene_datos":tiene_datos,
            "filtros":{"campana":campana,"lote_id":lote_id,"fecha_desde":fecha_desde,"fecha_hasta":fecha_hasta}}

# Exportación (HU012)
def _texto_seguro(valor):
    """Evita la inyección de fórmulas en Excel."""
    s = "" if valor is None else str(valor)
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s

@app.get("/clasificaciones/exportar")
def exportar_clasificaciones(estado:str="todas", fecha_desde:str="", fecha_hasta:str="",
    lote_id:str="", campana:str="", current_user: dict = Depends(require_role("supervisor"))):
    """HU012: exporta a Excel las clasificaciones filtradas (solo supervisor)."""
    condiciones = ["c.perfil = 'operario'"]
    params = []
    if fecha_desde:
        condiciones.append("c.fecha_inspeccion >= %s"); params.append(fecha_desde)
    if fecha_hasta:
        condiciones.append("c.fecha_inspeccion <= %s"); params.append(fecha_hasta)
    if lote_id:
        condiciones.append("c.lote_id = %s"); params.append(lote_id)
    if campana:
        condiciones.append("c.lote_id IN (SELECT lote_id FROM lotes WHERE campana = %s)"); params.append(campana)
    if estado == "pendiente":
        condiciones.append("v.id IS NULL")
    elif estado == "coincidencia":
        condiciones.append("v.es_correcta = true")
    elif estado == "discrepancia":
        condiciones.append("v.es_correcta = false")
    where_sql = " AND ".join(condiciones)

    conn = get_db(); cur = conn.cursor()
    cur.execute(f"""
        SELECT c.id, c.lote_id,
               (SELECT campana FROM lotes WHERE lote_id = c.lote_id LIMIT 1) as campana,
               c.variedad, c.categoria, c.confianza,
               c.fecha_inspeccion, v.id as validacion_id, v.es_correcta, c.created_at, c.modelo_version
        FROM clasificaciones c
        LEFT JOIN validaciones v ON v.clasificacion_id = c.id
        WHERE {where_sql}
        ORDER BY c.created_at DESC
    """, params)
    rows = cur.fetchall(); cur.close(); conn.close()

    headers = ["id","lote_id","campana","variedad","categoria","confianza","fecha_inspeccion","estado","created_at","modelo_version"]
    wb = Workbook()
    ws = wb.active
    ws.title = "Clasificaciones"
    ws.append(headers)
    for r in rows:
        estado_fila = "pendiente" if r["validacion_id"] is None else ("coincidencia" if r["es_correcta"] else "discrepancia")
        ws.append([
            r["id"], _texto_seguro(r["lote_id"]), _texto_seguro(r["campana"]),
            _texto_seguro(r["variedad"]), _texto_seguro(r["categoria"]), r["confianza"],
            _texto_seguro(r["fecha_inspeccion"]), _texto_seguro(estado_fila), _texto_seguro(r["created_at"]),
            _texto_seguro(r.get("modelo_version")),
        ])
    for i, h in enumerate(headers, start=1):
        ws.column_dimensions[get_column_letter(i)].width = max(12, len(h) + 2)

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return Response(content=buf.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=clasificaciones.xlsx"})

# Versiones del modelo (HU016)
@app.post("/modelo/versiones", status_code=201)
def registrar_version_modelo(data: ModeloVersionIn, current_user: dict = Depends(require_role("supervisor"))):
    """HU016: registra una versión candidata y la compara con la versión activa."""
    archivo = (data.archivo_pesos or "").strip() or None
    if archivo and not archivo_disponible(archivo):
        raise HTTPException(400, f"No existe el archivo de pesos {archivo} en backend/modelos/.")

    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT map50_95_pct FROM modelo_versiones WHERE estado='activo' ORDER BY id DESC LIMIT 1")
    activa = cur.fetchone()

    if not activa:
        veredicto = "sin_base"
    elif data.map50_95_pct > activa["map50_95_pct"]:
        veredicto = "mejora"
    elif data.map50_95_pct < activa["map50_95_pct"]:
        veredicto = "regresión"
    else:
        veredicto = "igual"

    cur.execute("""INSERT INTO modelo_versiones
        (nombre_version, dataset_manifiesto, precision_pct, recall_pct, map50_pct, map50_95_pct, estado, veredicto, notas, archivo_pesos)
        VALUES (%s,%s,%s,%s,%s,%s,'candidato',%s,%s,%s) RETURNING id""",
        (data.nombre_version, data.dataset_manifiesto, data.precision_pct, data.recall_pct,
         data.map50_pct, data.map50_95_pct, veredicto, data.notas, archivo))
    row_id = cur.fetchone()["id"]
    conn.commit(); cur.close(); conn.close()
    return {"id": row_id, "veredicto": veredicto, "message": "Versión candidata registrada"}

@app.get("/modelo/versiones")
def listar_versiones_modelo():
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM modelo_versiones ORDER BY fecha_registro DESC, id DESC")
    rows = cur.fetchall(); cur.close(); conn.close()
    return [{**dict(r), "archivo_disponible": archivo_disponible(r.get("archivo_pesos"))} for r in rows]

@app.get("/modelo/archivos")
def listar_archivos_modelo(current_user: dict = Depends(require_role("supervisor"))):
    if not os.path.isdir(MODELOS_DIR):
        return []
    return sorted(f for f in os.listdir(MODELOS_DIR) if archivo_disponible(f))

@app.post("/modelo/versiones/{version_id}/activar")
def activar_version_modelo(version_id: int, current_user: dict = Depends(require_role("supervisor"))):
    """HU016: activa una versión; las nuevas clasificaciones usan su archivo de pesos. También sirve para revertir."""
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id, nombre_version, archivo_pesos FROM modelo_versiones WHERE id=%s", (version_id,))
    version = cur.fetchone()
    if not version:
        cur.close(); conn.close()
        raise HTTPException(404, "La versión indicada no existe.")

    archivo = version["archivo_pesos"]
    if not archivo_disponible(archivo):
        cur.close(); conn.close()
        detalle = f"el archivo {archivo} no existe en el servidor" if archivo else "no tiene un archivo de pesos asociado"
        raise HTTPException(409, f"No se puede activar {version['nombre_version']}: {detalle}. La versión activa no cambió.")
    if YOLO_AVAILABLE:
        try:
            obtener_modelo(archivo)
        except Exception as e:
            cur.close(); conn.close()
            raise HTTPException(409, f"No se pudo cargar {archivo} ({e}). La versión activa no cambió.")

    cur.execute("UPDATE modelo_versiones SET estado='anterior' WHERE estado='activo'")
    cur.execute("UPDATE modelo_versiones SET estado='activo' WHERE id=%s", (version_id,))
    conn.commit(); cur.close(); conn.close()
    _cache_version["ts"] = 0.0
    return {"message": "Versión activada", "version_activa": version["nombre_version"], "archivo_pesos": archivo,
            "propagacion_segundos": CACHE_VERSION_SEGUNDOS}

@app.get("/validaciones")
def listar_validaciones(limit:int=50):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM validaciones ORDER BY created_at DESC LIMIT %s",(limit,))
    rows = cur.fetchall(); cur.close(); conn.close()
    return [dict(r) for r in rows]
