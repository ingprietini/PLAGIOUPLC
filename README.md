# AntiPlagio

Detector de plagio inteligente para textos largos (hasta 100,000 palabras). Analiza similitudes, busca fuentes en la web, en bases académicas y en repositorios de tesis de Perú y Latinoamérica, detecta texto generado por IA y genera estadísticas de legibilidad. Está preparado para muchos usuarios a la vez (ver [Búsqueda de fuentes con muchos usuarios](#búsqueda-de-fuentes-con-muchos-usuarios)).

---

## Tabla de contenidos

- [Stack tecnológico](#stack-tecnológico)
- [Quick start](#quick-start)
- [Arquitectura](#arquitectura)
- [Uso](#uso)
- [API REST](#api-rest)
- [Descarga de informes](#descarga-de-informes)
- [WebSocket](#websocket--progreso-en-tiempo-real)
- [Motores de análisis](#motores-de-análisis)
- [Configuración](#configuración)
- [Solución de problemas](#solución-de-problemas)
- [Estructura del proyecto](#estructura-del-proyecto)
- [Desarrolladores](#desarrolladores)

---

## Stack tecnológico

| Capa | Tecnología |
|---|---|
| Frontend | Next.js 14 (App Router, React, TypeScript, Tailwind CSS) |
| Backend | Python 3.14+ — FastAPI, SQLAlchemy, scikit-learn |
| Base de datos | SQLite (desarrollo local) · Postgres (producción) |
| Búsqueda de fuentes | Índice local propio · APIs con clave (Serper, Brave, Google CSE, SearXNG) · buscadores sin clave vía ddgs · OpenAlex, Crossref, Wikipedia · ALICIA y LA Referencia |
| Detección de IA | lmscan — análisis estadístico offline (25 features, 9 LLMs) |
| Archivos | pypdfium2 y pdfplumber (PDF), python-docx (DOCX/DOC), zipfile+xml (ODT) |

---

## Quick start

```bash
# Instalar dependencias del frontend
pnpm --dir frontend install

# Instalar dependencias del backend
python -m pip install -r backend/requirements.txt
```

Inicia el backend desde la carpeta `backend`:

```powershell
cd backend
python -m uvicorn main:app --reload --port 8000
```

En otra terminal inicia el frontend:

```powershell
cd frontend
pnpm dev
```

Abre [http://localhost:3000](http://localhost:3000). La API queda disponible en
[http://localhost:8000](http://localhost:8000).

También hay scripts en el `package.json` raíz: `pnpm frontend`, `pnpm backend`,
`pnpm dev` y `pnpm build`. Para desarrollo en Windows se recomienda ejecutar frontend
y backend en terminales separadas con los comandos anteriores.

---

## Arquitectura

```
┌──────────────────────────────────────────────────────────────────┐
│  Frontend (Next.js :3000)                                        │
│  ┌──────────┐  ┌──────────────┐  ┌────────────┐  ┌───────────┐  │
│  │ Upload   │  │ Analysis     │  │ Results    │  │ Citas     │  │
│  │ + Text   │  │ Progress     │  │ Dashboard  │  │ APA/MLA/  │  │
│  │          │  │ (WebSocket)  │  │            │  │ Chicago   │  │
│  └────┬─────┘  └──────┬───────┘  └─────┬──────┘  └─────┬─────┘  │
│       └───────────────┴────────────────┴───────────────┘         │
│                           │ REST + WS                           │
└───────────────────────────┼──────────────────────────────────────┘
                            │
┌───────────────────────────┼──────────────────────────────────────┐
│  Backend (FastAPI :8000)  ▼                                      │
│  ┌──────────────────────────────────────────────────────────┐   │
│  │  POST /api/analyze  │  POST /api/upload                  │   │
│  │  GET  /api/analyze/{id}  │  WS /ws/analyze/{id}         │   │
│  │  POST /api/format/citation  │  GET /api/styles           │   │
│  │  GET .../report/pdf|docx                                  │   │
│  │  GET  /api/health                                         │   │
│  └──────────────────────────────────────────────────────────┘   │
│                           │                                      │
│  ┌────────────────────────┴──────────────────────────────────┐  │
│  │  Procesamiento                                             │  │
│  │  ┌──────────┐  ┌──────────┐  ┌────────┐  ┌───────────┐   │  │
│  │  │Lectura   │  │Detección │  │Motores │  │Generación │   │  │
│  │  │archivos  │  │de IA     │  │plagio  │  │citas      │   │  │
│  │  │(txt/pdf/ │  │(lmscan)  │  │(Winnow │  │(APA/MLA/  │   │  │
│  │  │ docx/odt)│  │          │  │+TF-IDF)│  │ Chicago)  │   │  │
│  │  └──────────┘  └──────────┘  └────────┘  └───────────┘   │  │
│  └───────────────────────────────────────────────────────────┘  │
│                           │                                      │
│  ┌────────────────────────┴──────────────────────────────────┐  │
│  │  Búsqueda web (DuckDuckGo / Google)                       │  │
│  │  → consulta por fragmentos, normalización de URLs,       │  │
│  │    hidratación HTML, límite de concurrencia y timeouts     │  │
│  └───────────────────────────────────────────────────────────┘  │
│                           │                                      │
│  ┌────────────────────────┴──────────────────────────────────┐  │
│  │  SQLite local / Postgres en producción (SQLAlchemy)       │  │
│  │  analyses │ sources │ suggestions                         │  │
│  └───────────────────────────────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────┘
```

---

## Uso

1. **Subir archivo** — arrastrá o seleccioná `.txt`, `.pdf`, `.docx`, `.doc` u `.odt`
2. **Pegar texto** — escribí o pegá el texto (mín. 50 palabras, máx. 100k)
3. **Analizar** — el backend procesa en tiempo real con WebSocket (legibilidad → detección IA → búsqueda web → winnowing → TF-IDF → sugerencias)
4. **Resultados** — similitud global, métricas de legibilidad, detección estadística de IA, fuentes separadas entre coincidencias textuales verificadas y similitud temática, y sugerencias con ejemplos.
5. **Exportar** — descarga el informe completo como PDF o DOCX desde la página de resultados.
6. **Citas y mejora** — usa el generador de citas APA 7.ª, MLA 9.ª o Chicago 17.ª, y el mejorador de texto independiente.

---

## API REST

### `POST /api/analyze`

Enviar texto para análisis.

**Request** (`multipart/form-data`):

| Campo | Tipo | Obligatorio | Descripción |
|---|---|---|---|
| `text` | string | sí | Texto a analizar (50–100k palabras) |
| `title` | string | no | Título opcional del análisis |
| `scan_sites` | string | no | Hasta 5 sitios (dominios o URLs, separados por comas o espacios) que se escanean a fondo además de la búsqueda. Solo dominios públicos en los puertos 80/443 |

**Response** `200`:

```json
{
  "status": "ok",
  "id": "uuid-del-analisis",
  "word_count": 1234
}
```

**Errors**: `400` si el texto excede 100k palabras o tiene menos de 50, o si `scan_sites` tiene un
sitio no válido (dirección IP, nombre interno, otro puerto) o más de 5.

---

### `POST /api/upload`

Subir archivo para análisis. El backend extrae el texto y lo almacena.

**Request** (`multipart/form-data`):

| Campo | Tipo | Obligatorio | Descripción |
|---|---|---|---|
| `file` | file | sí | `.txt`, `.pdf`, `.docx`, `.doc`, `.odt` (máx. 50 MB) |
| `scan_sites` | string | no | Igual que en `POST /api/analyze` |

**Response** `200`:

```json
{
  "status": "ok",
  "id": "uuid-del-analisis",
  "word_count": 1234,
  "filename": "documento.pdf"
}
```

---

### `GET /api/analyze/{id}`

Obtener resultados completos de un análisis.

**Response** `200`:

```json
{
  "id": "uuid",
  "title": "Título del análisis",
  "word_count": 1234,
  "status": "completed",
  "progress": 100,
  "error": null,
  "stats": {
    "overall_similarity": 15.3,
    "max_similarity": 24.1,
    "avg_similarity": 8.2,
    "sources_above_threshold": 3,
    "total_sources": 12,
    "unique_sources": 8,
    "sources_checked": 34,
    "word_count": 1234,
    "readability": { "...": "..." },
    "ai_detection": { "...": "..." }
  },
  "sources": [
    {
      "id": "uuid",
      "url": "https://ejemplo.com",
      "title": "Página encontrada",
      "similarity": 24.1,
      "matched_text": [
        {
          "matched_phrase": "frase coincidente",
          "source_excerpt": "Fragmento de la página de origen",
          "text_excerpt": "Fragmento correspondiente del texto analizado"
        }
      ],
      "source_snippet": "Resumen devuelto por el buscador",
      "match_confidence": 0.72,
      "content_quality": 0.81,
      "short_page_penalty": 0,
      "source_word_count": 420
    }
  ],
  "suggestions": [
    {
      "id": "uuid",
      "type": "readability",
      "severity": "medium",
      "suggestion": "Oraciones demasiado largas...",
      "explanation": "Promedio actual: 28 palabras...",
      "improved_example": "Esta es una oración más corta. Y esta es otra."
    }
  ],
  "created_at": "2026-06-20T12:00:00",
  "completed_at": "2026-06-20T12:01:30"
}
```

**Campos de `status`**:

| Valor | Significado |
|---|---|
| `pending` | Creado, no ha comenzado |
| `processing` | En curso (consultar WebSocket para progreso) |
| `completed` | Finalizado correctamente |
| `failed` | Error durante el análisis (`error` contiene el detalle) |

**Campos de `stats`**:

| Campo | Tipo | Descripción |
|---|---|---|
| `overall_similarity` | number | Score compuesto: pico máximo + 2% por cada fuente sobre umbral |
| `max_similarity` | number | Mayor coincidencia individual encontrada |
| `avg_similarity` | number | Promedio de fuentes que superan el umbral de plagio |
| `sources_above_threshold` | number | Fuentes que superan el umbral mínimo de similitud |
| `total_sources` | number | Total de fuentes con cualquier coincidencia |
| `unique_sources` | number | Cantidad de URLs únicas |
| `sources_checked` | number | Fuentes normalizadas incluidas en la comparación |
| `avg_match_confidence` | number | Confianza promedio por fuente, en escala 0–1 |
| `avg_source_content_quality` | number | Calidad promedio del contenido de las fuentes, en escala 0–1 |
| `readability` | object | Métricas Flesch y Coleman-Liau |
| `ai_detection` | object o `null` | Resultado estadístico de detección de IA |

Los registros antiguos siguen siendo compatibles: `matched_text` se devuelve como
una lista de segmentos incluso si el registro guardado usaba el formato legado. Los
campos de métricas de fuente pueden ser `null` en análisis previos a su incorporación.

---

## Descarga de informes

Ambas rutas requieren un análisis existente. La interfaz solo habilita las descargas
cuando el estado es `completed`.

### `GET /api/analyze/{id}/report/pdf`

Descarga un informe PDF con el resumen de métricas, fuentes encontradas, hallazgos y
sugerencias, detalle de coincidencias y el texto original con anotaciones de
coincidencias textuales verificables cuando están disponibles.

**Response**: archivo `application/pdf`.

### `GET /api/analyze/{id}/report/docx`

Descarga un documento Word con el resumen, las fuentes, sugerencias, detalle de
coincidencias y el texto original.

**Response**: archivo
`application/vnd.openxmlformats-officedocument.wordprocessingml.document`.

Las dos rutas devuelven `404` si no existe el identificador. La generación de PDF
requiere `reportlab`, incluido en `backend/requirements.txt`.

---

### `POST /api/format/citation`

Generar una cita en APA, MLA o Chicago.

**Request** (`multipart/form-data`):

| Campo | Tipo | Obligatorio | Descripción |
|---|---|---|---|
| `style` | string | sí | `apa`, `mla` o `chicago` |
| `source_type` | string | sí | `web`, `book` o `journal` |
| `author` | string | no | Autor(es) |
| `title` | string | no | Título |
| `year` | string | no | Año |
| `url` | string | no | URL |
| `publisher` | string | no | Editorial |
| `journal` | string | no | Revista |
| `volume` / `issue` / `pages` | string | no | Datos de publicación |
| `doi` | string | no | DOI |
| `site_name` | string | no | Sitio web |

**Response** `200`:

```json
{
  "status": "ok",
  "citation": "Apellido, A. (2024). Título del artículo...",
  "style": "apa"
}
```

---

### `GET /api/styles`

```json
{
  "status": "ok",
  "styles": {
    "apa": "APA 7ª edición",
    "mla": "MLA 9ª edición",
    "chicago": "Chicago 17ª edición",
    "ieee": "IEEE"
  }
}
```

`GET /api/styles` actualmente también anuncia `ieee`, pero `POST /api/format/citation`
y el selector de la interfaz solo generan APA, MLA y Chicago.

### `GET /api/health`

```json
{
  "status": "ok",
  "timestamp": "2026-06-20T12:00:00",
  "database": "postgresql"
}
```

`database` indica qué base usa el servidor: `postgresql` o `sqlite`. Sirve para comprobar que
`DATABASE_URL` se aplicó en Render.

### `GET /api/diagnostics/search`

Estado de la búsqueda de fuentes desde el servidor:

- prueba directa de cada buscador y API (se repite como máximo cada 60 s);
- proveedores en pausa por fallos y cupos diarios usados (`traffic`, `usage_today`);
- análisis en curso y en cola (`queue`);
- tamaño del índice local (`local_index`).

---

## WebSocket — Progreso en tiempo real

### `WS /ws/analyze/{id}`

Conectarse después de crear un análisis (`POST /api/analyze` o `POST /api/upload`). El servidor envía mensajes JSON durante todo el proceso.

| Tipo | Cuándo | Contenido |
|---|---|---|
| `status` | Inicio | `{ "type": "status", "status": "processing", "progress": 0, "message": "..." }` |
| `progress` | Cada paso | `{ "type": "progress", "progress": 30, "message": "..." }` |
| `source_checking` | Al comparar cada fuente | `{ "type": "source_checking", "progress": 45, "message": "...", "source": { "index": 1, "total": 10, "url": "...", "title": "..." } }` |
| `complete` | Fin exitoso | `{ "type": "complete", "stats": {...}, "sources_count": N, "suggestions_count": N }` |
| `error` | Error | `{ "type": "error", "message": "..." }` |

**Flujo de progreso**:

```
  0% ── Inicio
  5% ── Legibilidad (Flesch, Coleman-Liau)
  8% ── Detección de IA (lmscan)
 10-24% ─ Búsqueda web e hidratación del contenido de páginas
 30-60% ─ Winnowing (fingerprinting + Jaccard)
 60-75% ─ TF-IDF (similitud coseno)
 75-85% ─ Sugerencias de mejora (con ejemplos)
 85-100% ─ Guardado en base de datos
```

---

## Motores de análisis

### Detección de plagio

Cada fuente se compara con el documento por separado (`plagiarism/alignment.py`); la similitud
es la parte del documento cuyas palabras proceden de alguna fuente.

| Tipo | Técnica | Detecta |
|---|---|---|
| **Copia literal** | Huellas de 5 palabras normalizadas como semillas, extendidas palabra por palabra mientras ambos textos sigan iguales. Los tramos se unen solo si están en el mismo orden y a la misma distancia en el documento y en la fuente, con hasta `MATCH_GAP_WORDS` palabras cambiadas | Párrafos copiados, también con retoques |
| **Paráfrasis** | TF-IDF de n-gramas de caracteres entre oraciones, ajustado solo con ese par documento-fuente, más coincidencia de raíces | Oraciones reescritas, reordenadas o con sinónimos |
| **Citas** | Tramos literales entre comillas | Se informan como cita y no suman a la similitud (`EXCLUDE_QUOTES`) |

- **Tramo mínimo**: `MIN_MATCH_WORDS` palabras con al menos `MIN_MATCH_CONTENT_WORDS` palabras con
  contenido distintas. Así una frase hecha ("de la base de datos") o una celda repetida de una
  tabla no se informa como copia.
- **No son copia**: la bibliografía del documento (`EXCLUDE_BIBLIOGRAPHY`; también líneas sueltas con
  formato de referencia), la lista de referencias de la fuente y títulos de obras citados.
- **Fragmentos alineados**: cada coincidencia guarda el fragmento del documento y el de la fuente
  que coinciden de verdad, con la posición para resaltarlos en pantalla.
- **Lectura del documento**: los DOCX se leen en orden (párrafos, tablas y controles de contenido) y
  los títulos, celdas y elementos de lista se tratan como oraciones separadas.
- **Determinista**: el mismo documento y la misma fuente dan siempre el mismo valor.

### Detección de texto generado por IA

Usa **lmscan** — biblioteca open-source Apache 2.0 que evalúa 25 features estadísticos:

- Burstiness (variación en longitud de oraciones)
- Entropía del texto y entropía de caracteres
- Desviación de la ley de Zipf
- Densidad de "slop words" y marcadores de chatbot
- Diversidad de vocabulario (hapax legomena, lexical density)
- Repetición de n-gramas (bigramas, trigramas, long n-gramas)
- Ratio de voz pasiva, conectores, hedging, contracciones
- Densidad de patrones de lista y diversidad de aperturas de oraciones

Atribuye el texto a modelos/familias cuando la biblioteca proporciona esa información. El resultado incluye probabilidad base y ajustada, veredicto, confianza, indicadores, tiempo de análisis y atribución por modelo.

> **Limitación**: es detección estadística, no un clasificador neuronal. Textos académicos formales o muy estructurados pueden generar falsos positivos.

### Sugerencias de mejora

Cada sugerencia incluye un **ejemplo mejorado** generado automáticamente a partir del texto real del usuario:

| Problema | Ejemplo generado |
|---|---|
| Oraciones >25 palabras | Divide la primera oración larga por su conjunción central |
| Oraciones <10 palabras | Combina 2 oraciones cortas consecutivas con ", y" |
| Voz pasiva excesiva | Convierte "fue realizado" → "se realizó" |
| Párrafo >150 palabras | Parte el párrafo por la mitad |
| Faltan transiciones | Re-escribe añadiendo "Además", "Por otro lado", "En conclusión" |
| Palabras sobreutilizadas | Muestra la palabra repetida en contexto |

---

## Configuración

### Variables de entorno

Crear `backend/.env` (opcional, todo tiene defaults). El backend lo carga al arrancar;
las variables ya definidas en el entorno del proceso tienen prioridad:

```
# Búsqueda web con clave (recomendado con muchos usuarios)
SERPER_API_KEY=tu_clave

# Base de datos: SQLite local o Postgres
DATABASE_URL=sqlite:///./data/antiplagio.db
# DATABASE_URL=postgresql://usuario:contraseña@host:5432/antiplagio?sslmode=require
```

| Variable | Default | Descripción |
|---|---|---|
| `DATABASE_URL` | `sqlite:///./data/antiplagio.db` | URL de la base de datos: `sqlite:///...` o `postgres://` / `postgresql://...` |
| `POSTGRES_URL` | — | Alternativa a `DATABASE_URL`, usada solo si esta no está definida. Es el nombre que usan algunas integraciones (Neon, Supabase) |
| `SEARCH_WEB_ENGINES` | `google,yahoo,yandex,duckduckgo,bing,brave,mojeek,startpage` | Buscadores sin clave (vía ddgs), en orden rotativo. Se omiten los que la versión instalada de ddgs no ofrece (en la 9.16: google, bing y yandex) |
| `GOOGLE_API_KEY` / `GOOGLE_CSE_ID` | — | Google Custom Search (opcional) |
| `MAX_SOURCES_TO_CHECK` | `100` | Páginas que se descargan y comparan por análisis |
| `MAX_RESULTS_PER_QUERY` | `10` | Resultados pedidos al buscador por consulta (con Serper o Google CSE, hasta 10 cuestan lo mismo que 1) |

Todas pueden definirse en `backend/.env` o en el entorno del proceso. Las variables de
búsqueda con muchos usuarios están en la sección siguiente.

### Base de datos en producción (Render)

El backend corre en Render, cuyo disco es efímero en el plan gratis: con SQLite, los
análisis y la caché de búsquedas se borran en cada reinicio o despliegue (y el servicio
gratis se reinicia al despertar tras inactividad). Si el backend detecta que corre en
Render con SQLite, lo avisa en los logs.

1. Crea una base Postgres (por ejemplo Neon o Supabase) y copia su URL de conexión con
   pooler.
2. En Render, en el servicio del backend: **Environment → Add Environment Variable**,
   `DATABASE_URL` = esa URL.
3. Guarda con **Save, rebuild, and deploy** (o lanza **Manual Deploy**): con "Save only" el
   servicio sigue con la configuración anterior. Las tablas se crean solas al arrancar el
   backend; no hay migraciones que correr. En los logs debe aparecer
   `Base de datos: postgresql (host)`, y `GET /api/health` debe responder
   `"database": "postgresql"`.

Detalles que el backend resuelve solo:

- Acepta `postgres://` y `postgresql://` (driver `psycopg2-binary`).
- Ignora los parámetros `supa` y `pgbouncer` que agregan algunas integraciones y que
  libpq no reconoce.
- Mantiene un grupo de conexiones (`DB_POOL_SIZE`, por defecto 5) y comprueba cada una antes de
  usarla, porque Neon suspende la base cuando no se usa. Así no abre una conexión TLS nueva por consulta.
- Elimina los caracteres NUL (`\x00`) antes de guardar, porque Postgres los rechaza y son
  frecuentes en texto extraído de PDFs.

Para probar Postgres en local, pon la URL en `backend/.env` como `DATABASE_URL`.

### Búsqueda de fuentes con muchos usuarios

Los buscadores sin clave (Google, Bing, Yahoo… vía ddgs) bloquean la IP de un servidor
compartido cuando recibe muchas consultas. En Render se ve como "Consultas web respondidas:
17/40". Por eso la búsqueda combina varios métodos y reparte la carga entre todos los análisis:

1. **Índice local de fuentes** (`plagiarism/source_index.py`). Cada página, PDF o resumen
   que la plataforma descarga queda indexado por huellas (winnowing). Cada análisis consulta
   primero este índice; solo busca en internet las oraciones que siguen sin fuente. Cuanto
   más se usa la plataforma, menos consultas externas hace: un texto copiado de una fuente
   ya vista se resuelve en segundos y sin ninguna búsqueda web.
2. **API web con clave** (`SERPER_API_KEY`, `BRAVE_API_KEY`, Google CSE o `SEARXNG_URL`).
   Si hay una configurada, se usa primero; si responde, no se consultan los buscadores sin clave.
3. **Buscadores sin clave**, con interruptor global. Un buscador que falla
   `ENGINE_MAX_CONSECUTIVE_FAILS` veces seguidas se pausa para todos los análisis (2 min,
   duplicándose hasta 30 min) y después se prueba con una sola consulta.
4. **Frase exacta en Wikipedia** (API oficial, rápida y sin bloqueos).
5. **Repositorios de tesis**: ALICIA (Concytec, todas las universidades peruanas) y LA
   Referencia (Latinoamérica). Se compara el resumen y, en las más relevantes, el texto
   completo del PDF.
6. **PDF completos**. En páginas de repositorios y revistas (DSpace, OJS) se sigue la etiqueta
   `citation_pdf_url` para leer el documento completo, no solo la ficha.
7. **Cualquier tipo de sitio** (`SITE_SEARCH_DOMAINS`). La búsqueda general no se limita a
   ningún tipo de sitio: devuelve artículos, tiendas, blogs, foros, noticias o cualquier otra
   página. Pero una ficha de Mercado Libre o un trabajo subido a Studocu casi nunca sale entre
   los primeros resultados aunque contenga el texto. Por eso, además, cada oración elegida se
   busca en un grupo de sitios con el operador `site:` (4 grupos de 10: tiendas; sitios de
   tareas; blogs, foros y documentos; sitios educativos, noticias y gobierno). Con Google (Serper
   o CSE) el grupo entero va en una consulta (`site:a OR site:b ...`); los buscadores sin clave
   no aceptan `OR` y reciben un sitio por consulta. Lo que se encuentra ahí tiene cupo propio de
   descargas (`MAX_SITE_SOURCES`). El informe separa la similitud por tipo de sitio: *Internet*,
   *Publicaciones académicas*, *Wikipedia*, *Tiendas en línea*, *Sitios de tareas y documentos*,
   *Foros, blogs y redes sociales*, *Sitios educativos y de referencia*, *Noticias y medios* y
   *Gobierno y organismos públicos*.
8. **Páginas de tiendas y aplicaciones JavaScript**. Además del texto visible se lee lo que la
   página declara para buscadores: `meta description`, datos estructurados JSON-LD (descripción
   de productos, reseñas, preguntas y respuestas de foros) y, si la página llega casi vacía, el
   estado inicial que trae embebido (`__NEXT_DATA__`, `__PRELOADED_STATE__`...). Las que siguen
   vacías (AliExpress, Temu) o rechazan la descarga directa (403 de Cloudflare, Studocu) se leen
   con un navegador remoto si se configura `PAGE_READER_URL`; si no, se comparan con el
   fragmento que dio el buscador.
9. **Enlaces citados en el documento** (`MAX_CITED_LINKS`). Las URL y los DOI que aparecen en el
   texto o en sus referencias se descargan y comparan siempre, sin depender de un buscador:
   copiar de una fuente citada sin comillas también es copia.
10. **Escaneo de sitios** (`plagiarism/site_scan.py`). Un buscador devuelve pocas páginas por
    consulta, pero cuando una página coincide, el mismo sitio suele tener más páginas copiadas.
    Se escanean a fondo los sitios con coincidencias y los que aparecen 3 o más veces en los
    resultados (`MAX_SCAN_SITES`), y los que indique el usuario en el formulario (`scan_sites`).
    Por cada sitio se buscan páginas sobre los temas del documento con su buscador interno
    (WordPress, Blogger), su mapa del sitio (`sitemap.xml`, también comprimido) y sus enlaces
    internos, y se comparan las más relacionadas. Se respeta `robots.txt` y el ritmo por sitio.
    No se escanean tiendas, sitios de tareas, repositorios ni redes sociales: ya se buscan con
    `site:` o con sus APIs.
11. **Páginas que piden iniciar sesión** (Mercado Libre redirige a los programas a una pantalla de
    verificación de cuenta). No se comparan ni se intenta saltar ese control, tampoco con
    `PAGE_READER_URL`. Se compara lo que los buscadores muestran de la página: cada consulta que la
    devuelve aporta otro fragmento, y en la pasada 3 se hacen hasta 8 búsquedas `site:` más en ese
    sitio para reunir más fragmentos. La fuente aparece marcada ("el sitio pide iniciar sesión") porque
    puede contener más texto copiado del que se pudo confirmar.
12. **Sitios indicados por el usuario** (`scan_sites`): además del escaneo, se busca el texto dentro de
    ellos con `site:` (`MAX_USER_SITE_QUERIES`). Así se encuentran también páginas de tiendas y de
    sitios que piden iniciar sesión, que no se pueden escanear.
13. **Orden de descarga**. Con más candidatos que `MAX_SOURCES_TO_CHECK`, se descargan primero los
    enlaces citados, luego las páginas cuyo fragmento del buscador ya contiene frases del
    documento, las que aparecen en varias búsquedas y los primeros resultados de cada consulta.

Las descargas solo van a direcciones públicas de internet (`plagiarism/netguard.py`): se rechazan
`localhost`, IP privadas, el servicio de metadatos de la nube y nombres internos, también en las
redirecciones. Así un enlace en el documento o un sitio indicado por el usuario no puede hacer que
el servidor pida direcciones de su red interna.

Además, todas las peticiones pasan por `plagiarism/traffic.py`:

- **Límites compartidos por proveedor**: ritmo y peticiones simultáneas. Si no hay turno en
  `PROVIDER_MAX_WAIT` segundos, la consulta se omite en vez de acumular cola.
- **Deduplicación**: dos análisis que piden lo mismo a la vez hacen una sola petición.
- **Cupos diarios** para APIs de pago.
- **Cola de análisis**: `MAX_CONCURRENT_ANALYSES` a la vez; el resto ve su posición en la cola.
- **Limpieza periódica** de cachés e índice vencidos (`CACHE_TTL_DAYS`).

| Variable | Default | Descripción |
|---|---|---|
| `SERPER_API_KEY` | — | Resultados de Google vía [serper.dev](https://serper.dev). **Recomendado para uso masivo** |
| `BRAVE_API_KEY` | — | Brave Search API |
| `SEARXNG_URL` | — | Instancia SearXNG propia (con formato JSON activado) |
| `OPENALEX_API_KEY` | — | Clave gratuita de OpenAlex; sin ella OpenAlex limita mucho a servidores compartidos |
| `ENABLE_ALICIA` / `ENABLE_LAREFERENCIA` | `true` | Repositorios de tesis de Perú y Latinoamérica |
| `MAX_REPOSITORY_QUERIES` | `8` | Consultas por repositorio y análisis |
| `MAX_REPOSITORY_FULLTEXT` | `8` | Tesis o artículos cuyo PDF completo se descarga por análisis |
| `MAX_WIKI_PHRASE_QUERIES` | `30` | Frases exactas buscadas en Wikipedia por análisis |
| `FOLLOW_PDF_LINKS` | `true` | Seguir `citation_pdf_url` hasta el PDF completo |
| `SITE_SEARCH_DOMAINS` | Mercado Libre, AliExpress, Amazon, Studocu, Brainly, Significados, gob.pe, El Comercio… (40 sitios, ver `config.py`) | Sitios donde además se busca con `site:`. Vacío = desactivado |
| `SITES_PER_QUERY` | `10` | Sitios por consulta con Google (`site:a OR site:b ...`) |
| `MAX_SITE_QUERIES` | `20` | Consultas dirigidas a esos sitios en la pasada 1 (la pasada 3 hace la mitad) |
| `MAX_SITE_SOURCES` | `20` | Páginas de esos sitios que se descargan con cupo propio |
| `MAX_CITED_LINKS` | `25` | Enlaces y DOI citados en el documento que se comparan. `0` = desactivado |
| `MAX_SCAN_SITES` | `4` | Sitios que se escanean a fondo por análisis (con coincidencias o frecuentes). `0` = desactivado |
| `MAX_SCAN_PAGES_PER_SITE` | `10` | Páginas relacionadas de cada sitio escaneado que se comparan |
| `MAX_USER_SCAN_SITES` | `5` | Sitios que el usuario puede pedir escanear |
| `MAX_USER_SCAN_PAGES` | `15` | Páginas relacionadas de cada sitio indicado por el usuario que se comparan |
| `MAX_USER_SITE_QUERIES` | `8` | Búsquedas `site:` en total a los sitios indicados por el usuario (encuentran páginas de tiendas o que piden iniciar sesión) |
| `PAGE_READER_URL` / `PAGE_READER_KEY` | — | Lector con navegador para páginas armadas con JavaScript o protegidas, con el formato de [Jina Reader](https://jina.ai/reader/) (p. ej. `https://r.jina.ai/` o una instancia propia). Recibe solo la URL de la fuente. Ritmo: `PROVIDER_LIMITS=reader=...`; cupo diario: `PROVIDER_DAILY_LIMITS=reader=...` |
| `ENABLE_LOCAL_INDEX` | `true` | Índice local de fuentes |
| `LOCAL_INDEX_MAX_CANDIDATES` | `25` | Fuentes del índice que se revisan por análisis |
| `LOCAL_INDEX_MAX_FINGERPRINTS` | `1500` | Tope de huellas por documento (limita el tamaño de la base) |
| `MAX_CONCURRENT_ANALYSES` | `2` | Análisis simultáneos; súbelo con más CPU y memoria |
| `PROVIDER_LIMITS` | — | Ritmo por proveedor: `nombre=peticiones_por_segundo/simultáneas`, p. ej. `serper=10/5,web=0.3/1` |
| `PROVIDER_MAX_WAIT` | `20` | Segundos máximos esperando turno antes de omitir una consulta |
| `PROVIDER_DAILY_LIMITS` | — | Cupo diario por API, p. ej. `serper=2000,brave_api=60` |
| `DB_POOL_SIZE` | `5` | Conexiones a Postgres que se mantienen abiertas |
| `CACHE_CLEANUP_HOURS` | `12` | Horas entre limpiezas de cachés e índice vencidos |

Recomendaciones para producción:

- **Configura `SERPER_API_KEY`** (o `BRAVE_API_KEY`). Es la única forma de buscar en toda la
  web de manera fiable con muchos usuarios; los buscadores sin clave quedan como respaldo.
- Pide una **clave gratuita de OpenAlex** (`OPENALEX_API_KEY`).
- Usa **Postgres** (`DATABASE_URL`): el índice local y las cachés se pierden con SQLite en Render.
- El plan gratis de Render tiene 0.1 CPU y 512 MB. Con más usuarios, sube de plan y aumenta
  `MAX_CONCURRENT_ANALYSES`.
- `GET /api/diagnostics/search` muestra qué proveedores responden, cuáles están en pausa y la cola.

### Parámetros de detección (variables de entorno)

| Parámetro | Default | Efecto |
|---|---|---|
| `SHINGLE_SIZE` | 5 | Palabras por huella (semilla de la copia literal) |
| `MIN_MATCH_WORDS` | 8 | Longitud mínima de un tramo copiado |
| `MIN_MATCH_CONTENT_WORDS` | 4 | Palabras con contenido distintas que debe tener un tramo copiado |
| `MATCH_GAP_WORDS` | 3 | Palabras cambiadas toleradas dentro de un tramo |
| `PARAPHRASE_THRESHOLD` | 0.72 | Similitud mínima de una paráfrasis (0–1, más alto = más estricta) |
| `SOURCE_FLAG_COVERAGE` | 1.0 | % del texto para marcar una fuente "con plagio" |
| `EXCLUDE_BIBLIOGRAPHY` / `EXCLUDE_QUOTES` | `true` | No contar referencias ni citas entre comillas |

Fijos en `config.py`: `MAX_WORD_LIMIT` (100 000 palabras) y `MAX_UPLOAD_SIZE` (50 MB).

---

## Solución de problemas

| Problema | Causa | Solución |
|---|---|---|
| Los análisis dan 0% o casi 0% aunque el texto esté copiado de internet | No hay búsqueda web: sin `SERPER_API_KEY`, los buscadores gratuitos bloquean la IP del servidor (en Render no responde ninguno) y el texto solo se compara con Wikipedia, bases académicas y repositorios. El resultado muestra "Este análisis no pudo buscar en internet" | Configura `SERPER_API_KEY` en el servidor. `GET /api/diagnostics/search` indica en `advice` qué falta |
| `table X has no column named Y` | La DB fue creada con un esquema anterior | Verifica qué base de datos está usando `DATABASE_URL` y aplica la migración correspondiente antes de borrar datos. Las métricas nuevas de fuente se guardan en el campo JSON existente, sin requerir columnas nuevas. |
| `PendingRollbackError` | Una transacción falló y no se hizo rollback | El servidor ya maneja esto automáticamente con `db.rollback()` |
| Los análisis o la caché desaparecen en Render | El backend usa SQLite y el disco de Render es efímero | Configura `DATABASE_URL` con Postgres (ver [Base de datos en producción](#base-de-datos-en-producción-render)) |
| `No module named 'psycopg2'` | Dependencias del backend desactualizadas | `python -m pip install -r backend/requirements.txt` |
| "Consultas web respondidas" baja (p. ej. 17/40) | Los buscadores sin clave bloquean la IP del servidor | Configura `SERPER_API_KEY` o `BRAVE_API_KEY`; revisa `GET /api/diagnostics/search` |
| No se detecta texto copiado de una ficha de Mercado Libre | Mercado Libre pide iniciar sesión a los programas: solo se compara lo que muestran los buscadores, y sin clave cada búsqueda dirigida cubre un solo sitio | Escribe `mercadolibre.com.mx` (o el país que corresponda) en "Escanear también estos sitios web"; configura `SERPER_API_KEY` |
| No se detecta texto copiado de AliExpress, Temu u otra tienda | La página se arma con JavaScript o bloquea la descarga directa: solo se compara el fragmento del buscador | Configura `PAGE_READER_URL`; agrega el sitio a `SITE_SEARCH_DOMAINS` si no está |
| Brave aparece en pausa en el diagnóstico | Brave cifra sus enlaces (`/go/v1/...`) y ddgs no puede leerlos | Es esperado; las consultas pasan a los demás buscadores |
| "Tu análisis está en cola" | Ya hay `MAX_CONCURRENT_ANALYSES` análisis en curso | Es esperado con muchos usuarios; con más CPU, sube `MAX_CONCURRENT_ANALYSES` |
| `/api/health` responde `"database": "sqlite"` en Render | `DATABASE_URL` no se aplicó | Revisa el nombre de la variable en el servicio y vuelve a desplegar (ver [Base de datos en producción](#base-de-datos-en-producción-render)) |
| WebSocket se cierra sin mensajes | Timeout en búsqueda web | Cada consulta tiene timeout de 15s; las que exceden se saltan |
| `uvicorn` no encontrado | Python Scripts no está en PATH | Usar `$env:PATH = "...;$env:PATH"` o la ruta absoluta |
| Detección de IA da falso positivo | Texto académico formal | Es esperado; la card muestra una advertencia al usuario |
| No aparece una coincidencia textual en una fuente | La fuente fue incluida por similitud temática o el buscador no proporcionó texto verificable | Revisa la tarjeta como fuente relacionada; no se presenta como cita textual comprobada |
| No se descarga el PDF | `reportlab` no está instalado o el análisis aún no terminó | Instala `backend/requirements.txt` y descarga cuando el estado sea `completed` |

---

## Estructura del proyecto

```
PageAntiplagio/
├── frontend/                    # Next.js 14
│   ├── app/
│   │   ├── analyze/page.tsx     # Página de análisis
│   │   └── results/[id]/page.tsx # Resultados
│   ├── components/
│   │   ├── AiDetectionCard.tsx
│   │   ├── AnalysisProgress.tsx
│   │   ├── PlagiarismStats.tsx
│   │   ├── ResultsDashboard.tsx
│   │   ├── SourceCard.tsx
│   │   ├── TextUpload.tsx
│   │   └── ui/                  # Componentes base (Button, Card, Badge...)
│   ├── lib/
│   │   └── api.ts               # Cliente HTTP, WebSocket y URL de informes
│   └── types/index.ts
├── backend/
│   ├── main.py                  # FastAPI (rutas + WebSocket + limpieza periódica)
│   ├── analysis_runner.py       # Ejecución en segundo plano, cola y progreso en vivo
│   ├── config.py                # Parámetros de configuración
│   ├── models/database.py       # SQLAlchemy (análisis, cachés, índice local, cupos)
│   ├── parser.py                # Extracción de texto (pdf, docx, odt)
│   ├── plagiarism/
│   │   ├── pipeline.py          # Pasadas de búsqueda, verificación y resultado
│   │   ├── search.py            # Proveedores de búsqueda, descarga de páginas y PDF
│   │   ├── traffic.py           # Límites compartidos, interruptores, cupos y deduplicación
│   │   ├── source_index.py      # Índice local de fuentes (huellas winnowing)
│   │   ├── cache.py             # Caché de búsquedas, páginas y fuentes por texto
│   │   ├── alignment.py         # Comparación: copia literal, paráfrasis y citas
│   │   ├── text_utils.py        # Tokenización y normalización
│   │   └── scoring.py           # Estadísticas
│   ├── nlp/
│   │   ├── readability.py       # Flesch, Coleman-Liau
│   │   └── suggestions.py       # Sugerencias con ejemplos mejorados
│   ├── ai_detector/
│   │   └── detector.py          # Wrapper de lmscan
│   └── apa/
│       └── formatter.py         # APA/MLA/Chicago
├── data/
│   └── antiplagio.db             # Base de datos SQLite (si se usa esta ruta)
└── README.md
```

La base de datos por defecto se configura en `backend/config.py` como
`sqlite:///./data/antiplagio.db`; la ruta relativa se resuelve desde el directorio
de ejecución del backend. En producción se usa Postgres mediante `DATABASE_URL` o
`POSTGRES_URL`.

---

## Desarrolladores

- Manuel Valencia de la O
- Carlos Adrian Ruiz Ocampo

---

## Licencia

MIT
