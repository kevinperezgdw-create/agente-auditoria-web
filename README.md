# Agente de Auditoría Editorial WordPress + Elementor

Sistema automatizado y **de solo lectura (`GET`)** que descarga las páginas publicadas de un sitio WordPress construido con Elementor, extrae su contenido limpio, detecta únicamente páginas nuevas o modificadas y genera reportes editoriales y de SEO en Markdown usando Gemini y una guía de tono propia.

> No se requieren conocimientos previos en agentes ni dependencias externas (`pip`): funciona con Python 3 estándar.

```mermaid
flowchart LR
    WP["WordPress REST API\n(solo lectura GET)"] --> EXT["wp_extractor.py\n(Limpieza Elementor)"]
    EXT --> CLEAN["paginas_limpias.json\n(UTF-8 sin BOM)"]
    CLEAN --> INC["agente_auditor.py\n(--incremental)"]
    STATE["estado_monitoreo.json\n(id + ultima_modificacion)"] <--> INC
    TONE["guia_tono.md\n(Voz de marca)"] --> INC
    INC --> GEM["Gemini API\n(x-goog-api-key)"]
    GEM --> REP["reportes/<id>_<titulo>.md\n(3 secciones obligatorias)"]
```

---

## 1. Arquitectura del proyecto

| Archivo / Carpeta | Rol en el sistema |
| :--- | :--- |
| [wp_extractor.py](wp_extractor.py) | Conector **solo lectura (`GET`)** a `/wp-json/wp/v2/pages`. Maneja paginación (`X-WP-TotalPages`), Basic Auth opcional, limpieza HTML de Elementor (`h1`–`h6`, `p`, `li`, `a.elementor-button` como `boton_cta`), extracción de `enlaces` (`interno`/`externo`) e `imagenes` (`src`/`alt`) y respaldo previo automático en `paginas_limpias_prev.json`. |
| [agente_auditor.py](agente_auditor.py) | Orquestador principal CLI. Gestiona `--sync`, detección incremental contra `estado_monitoreo.json`, envío seguro a Gemini (`x-goog-api-key` con respaldo automático `ai_studio` → `vertex_express` y reintentos con backoff ante HTTP `429`/`503`), validación de 3 secciones, generación automática de `resumen_ejecutivo_sitio.md` (`--summary` / `--no-summary`), `--url-map`, `--security` y escritura UTF-8 sin BOM. |
| [modulos/mapa_urls.py](modulos/mapa_urls.py) | Analizador de enlaces contextuales internos y externos (100 % Python estándar, 0 consumo de Gemini). Genera `mapa_urls.md` con inventario, páginas huérfanas, callejones sin salida y grafo `Origen → Destinos`. |
| [modulos/seguridad.py](modulos/seguridad.py) | Verificador de enlaces rotos (`HEAD` con fallback `GET` ligero), dominios externos inusuales, diff contra `paginas_limpias_prev.json` y consistencia de datos clave con Gemini. Genera `reporte_seguridad.md`. |
| [guia_tono.md](guia_tono.md) | **Fuente única de voz y estilo editorial.** Define personalidad, emisor/receptor, vocabulario clave, reglas de oro y prohibiciones. |
| [estado_monitoreo.json](estado_monitoreo.json) | Memoria incremental del sistema (`id` y `ultima_modificacion`). Permite omitir páginas sin cambios y ahorrar cuota de API. |
| [GEMINI.md](GEMINI.md) | Regla permanente del workspace (estándares de reportes, solo lectura en WordPress y protección de credenciales). |
| [.agents/skills/monitoreo-editorial/SKILL.md](.agents/skills/monitoreo-editorial/SKILL.md) | Workflow repetible listo para ejecutarse en Antigravity (`/monitoreo-editorial`). |
| [config.example.json](config.example.json) | Plantilla segura de configuración **sin credenciales reales** para clonar en nuevos sitios. |
| [.gitignore](.gitignore) | Bloquea `sitios/`, `config.json`, archivos `.env*`, salidas locales, cachés y temporales para evitar filtraciones en Git. |
| `sitios/<nombre>/` | Espacios aislados multi-sitio (no versionados). Cada sitio contiene su propio `config.json`, `guia_tono.md`, `estado_monitoreo.json`, `paginas_limpias.json`, `paginas_limpias_prev.json`, `reportes/`, `historial/` (`linea_base/` y versiones archivadas), `mapa_urls.md`, `reporte_seguridad.md` y opcionalmente `resumen_ejecutivo_sitio.md`. |
| `paginas_limpias.json` | Inventario normalizado generado automáticamente por `wp_extractor.py` (UTF-8 sin BOM). |
| `reportes/` | Reportes individuales `<id>_<titulo>.md` con 3 secciones: Diagnóstico, Tabla comparativa y Ajustes SEO en Elementor. |
| [resumen_ejecutivo_sitio.md](resumen_ejecutivo_sitio.md) | Consolidación priorizada de hallazgos de todo el sitio (Alta, Media y Baja/SEO). |
| [visor_reportes.py](visor_reportes.py) | Servidor web local de solo lectura (`127.0.0.1`, librería estándar de Python) con lista blanca estricta para consultar los documentos y reportes. |
| [visor/index.html](visor/index.html) | Interfaz web offline autocontenida (modo claro/oscuro, buscador, badges SEO y botón *"Copiar propuesta"*). |

---

## 2. Checklist para clonar el sistema en un sitio WordPress nuevo

1. **Requisitos previos:**
   - Python **3.10 o superior** instalado (`python --version`). No requiere `pip install`.
   - Copiar esta carpeta del proyecto a un nuevo directorio (por ejemplo `Agente-MiSitio/`).
2. **Crear Contraseña de Aplicación de solo lectura en WordPress:**
   - En el panel de WordPress, crea un usuario dedicado con permisos mínimos de lectura (sin permisos de edición ni publicación).
   - Entra a **Usuarios → Perfil → Contraseñas de aplicación**.
   - Asigna un nombre descriptivo (ej. `AgenteEditorialSoloLectura`), genera la contraseña y guárdala en un lugar seguro.
   - *(El script solo ejecuta peticiones HTTP `GET`; nunca modifica contenido en WordPress.)*
3. **Obtener una API Key de Gemini:**
   - Genera tu clave desde Google AI Studio o Google Cloud.
   - Nunca la compartas ni la subas a repositorios Git.
4. **Configurar credenciales locales (`config.json`):**
   - Copia `config.example.json` como `config.json`:
     ```powershell
     Copy-Item config.example.json config.json
     ```
   - Completa los 4 campos en `config.json` usando tus valores reales (placeholder ilustrativo):
     ```json
     {
       "gemini_api_key": "TU_GEMINI_API_KEY",
       "wp_url": "https://tusitio.edu.co",
       "wp_user": "usuario_solo_lectura",
       "wp_app_password": "xxxx xxxx xxxx xxxx xxxx xxxx"
     }
     ```
   - Verifica que `config.json` aparezca listado en `.gitignore`.
5. **Adaptar la identidad editorial y reiniciar estado:**
   - Edita `guia_tono.md` con la voz, vocabulario, lema y reglas del nuevo sitio.
   - Si clonaste la carpeta con datos de otro sitio, elimina `estado_monitoreo.json`, `paginas_limpias.json` y los `.md` anteriores de `reportes/`.
6. **Validar en seco y hacer una prueba piloto de 1 página:**
   ```powershell
   python agente_auditor.py --sync --incremental --dry-run
   python agente_auditor.py --ids <ID_DE_PRUEBA>
   ```
   - Revisa que se cree `reportes/<ID>_<titulo>.md` en UTF-8 con las 3 secciones completas antes de lanzar la auditoría de todo el sitio.

---

## 3. Comandos de operación diaria (multi-sitio y raíz)

El motor soporta múltiples sitios desde una única instalación usando `--init-site <nombre>` y `--site <nombre>` (si se omite `--site`, mantiene compatibilidad leyendo y guardando en la raíz del proyecto).

### Inicializar un nuevo sitio
```powershell
python agente_auditor.py --init-site mi-sitio
```
Crea `sitios/mi-sitio/` copiando `config.example.json` → `config.json` y `guia_tono.md` (sin sobrescribir archivos existentes si vuelves a ejecutarlo).

| Objetivo | Comando |
| :--- | :--- |
| **Crear carpeta para un sitio nuevo** | `python agente_auditor.py --init-site mi-sitio` |
| **Descargar páginas limpias de un sitio** (`GET` WordPress) | `python wp_extractor.py --site mi-sitio` |
| **Ver qué páginas son nuevas o cambiaron** (`GET`, **0 consumo** de Gemini) | `python agente_auditor.py --site mi-sitio --sync --incremental --dry-run` |
| **Sincronizar y auditar solo páginas nuevas o modificadas** | `python agente_auditor.py --site mi-sitio --sync --incremental` |
| **Auditar o reauditar una página específica** | `python agente_auditor.py --site mi-sitio --ids 4739` |
| **Auditar usando solo el `paginas_limpias.json` local del sitio** | `python agente_auditor.py --site mi-sitio --incremental` |
| **Simular consolidación del resumen ejecutivo** (`0` consumo de Gemini) | `python agente_auditor.py --site mi-sitio --summary --dry-run` |
| **Generar solo `resumen_ejecutivo_sitio.md`** (desde `reportes/`, sin re-auditar) | `python agente_auditor.py --site mi-sitio --summary` |
| **Generar Mapa de URLs contextuales** (`0` consumo de Gemini) | `python agente_auditor.py --site mi-sitio --url-map` |
| **Simular Mapa de URLs y Seguridad editorial** (`0` peticiones externas / Gemini) | `python agente_auditor.py --site mi-sitio --security --dry-run` |
| **Ejecutar Mapa de URLs + Seguridad y anomalías** (enlaces rotos, diff y consistencia) | `python agente_auditor.py --site mi-sitio --sync --security` |
| **Auditar omitiendo la generación del resumen ejecutivo** | `python agente_auditor.py --site mi-sitio --sync --incremental --no-summary` |
| **Ajustar pausa o modelo** | `python agente_auditor.py --site mi-sitio --sync --incremental --delay 6 --model gemini-3.5-flash-lite` |
| **Congelar Línea Base inmutable** (`historial/linea_base/`) | `python agente_auditor.py --site mi-sitio --freeze-baseline` |
| **Simular congelación de Línea Base** (`0` escrituras) | `python agente_auditor.py --site mi-sitio --freeze-baseline --dry-run` |
| **Abrir visor web local multi-sitio** | `python visor_reportes.py` |

*(Si omites `--site mi-sitio`, los comandos operan directamente sobre los archivos en la raíz del proyecto.)*

### Línea Base inmutable y verificación automática de correcciones
- **Congelación automática y manual:** en sitios nuevos, la primera auditoría completa con `resumen_ejecutivo_sitio.md` congela automáticamente `historial/linea_base/`. Para sitios existentes, usa `--freeze-baseline` (nunca sobrescribe una línea base ya creada).
- **Auditoría comparativa:** antes de sobrescribir un reporte existente, el motor archiva la versión anterior en `historial/reportes/<id>_v<N>_<YYYY-MM-DD>.md`, numera hallazgos (`H-01`, `H-02`, ...), añade la sección `### 0. Verificación de correcciones` (`✅ Corregido`, `⚠️ Parcial`, `❌ Pendiente`, `🆕 Nuevo`), guarda `version` y conteos en `estado_monitoreo.json` e incluye **Progreso de Correcciones** en `resumen_ejecutivo_sitio.md`.

### Generación automática de `resumen_ejecutivo_sitio.md`
- Al finalizar una auditoría normal (sin `--dry-run` ni `--no-summary`), `agente_auditor.py` consolida automáticamente `resumen_ejecutivo_sitio.md` (UTF-8 sin BOM) si se auditó/actualizó al menos 1 página **o** si aún no existe el resumen y hay reportes en `reportes/`.
- Los enlaces de la matriz rápida se codifican como `[Ver reporte](reportes/archivo.md)` (incluyendo `%20` cuando hay espacios) para ser navegables directamente desde el visor web local.
- Ante errores transitorios HTTP `429` o `503` de Gemini, el cliente aplica reintentos automáticos con backoff exponencial (respetando `Retry-After` si la API lo incluye).

### Variables de entorno soportadas (alternativa a `config.json`)
Tanto `agente_auditor.py` como `wp_extractor.py` priorizan variables de entorno si están definidas:
- `GEMINI_API_KEY`
- `WP_URL`
- `WP_USER`
- `WP_APP_PASSWORD`

### Visor web local de reportes
Para revisar cómodamente todos los documentos maestros (`resumen_ejecutivo_sitio.md`, `guia_tono.md`, `README.md`) y los reportes individuales en el navegador sin dependencias externas ni CDN:

```powershell
python visor_reportes.py
```

Opciones disponibles:
- `--port 8765` (elige un puerto específico en `127.0.0.1`; si se omite, busca automáticamente uno libre si `8765` está ocupado).
- `--no-browser` (arranca el servidor sin abrir el navegador automáticamente).

Características incluidas:
- **Selector desplegable multi-sitio** en la cabecera del menú lateral izquierdo para alternar entre todas las carpetas detectadas dentro de `sitios/`.
- **Selector de versiones** en la cabecera del documento (`Versión actual (vN)`, versiones archivadas y `v1 — Línea Base`).
- **Exportación a PDF / impresión** mediante el botón **"Imprimir / Guardar PDF"** con estilos `@media print` en tema claro corporativo.
- **Menú lateral izquierdo fijo** con buscador en vivo por nombre, ID o URL.
- **Modo Claro y Modo Oscuro** persistente.
- **Resaltado visual** tipo badge para `[Revisión manual]` y etiquetas SEO (`H1`, `H2`, `H3`, `BOTON_CTA`, `P`, `LI`).
- **Botón "Copiar propuesta"** en cada fila de las tablas comparativas para pegar el texto limpio directamente en Elementor.
- **Seguridad estricta:** solo escucha en `127.0.0.1`, opera únicamente en lectura (`GET`) y bloquea cualquier archivo fuera de la lista blanca (jamás expone `config.json`).

---

## 4. Programación periódica en Windows (Programador de Tareas)

Para ejecutar el monitoreo incremental de forma automática (por ejemplo, todos los lunes a las 8:00 a. m.):

1. Abre **Programador de tareas** (`taskschd.msc`) y selecciona **Crear tarea...**
2. **Pestaña General:**
   - Nombre: `Agente Editorial - Monitoreo Incremental`
   - Marca *Ejecutar tanto si el usuario inició sesión como si no* (opcional) y evita permisos elevados innecesarios.
3. **Pestaña Desencadenadores → Nuevo:**
   - Selecciona **Semanalmente** (o **Diariamente**), elige día/hora y marca **Habilitado**.
4. **Pestaña Acciones → Nuevo:**
   - Acción: **Iniciar un programa**
   - Programa/script: ruta completa a `python.exe` (puedes obtenerla con `where python`).
   - Agregar argumentos: `agente_auditor.py --sync --incremental --delay 6`
   - **Iniciar en (obligatorio):** ruta absoluta de la carpeta del proyecto (por ejemplo `C:\ruta\a\agente-auditoria-web`).
   - *(Opcional para logs)* Usa `cmd.exe` con `/c python agente_auditor.py --sync --incremental --delay 6 >> logs\auditoria.log 2>&1` (sin imprimir credenciales).
5. **Validación:** haz clic derecho sobre la tarea → **Ejecutar** y comprueba la actualización de `estado_monitoreo.json` y nuevos archivos en `reportes/`.

---

## 5. Arquitectura recomendada para migrar a Google Cloud

El proyecto usa únicamente librería estándar de Python y ya acepta credenciales por variables de entorno, por lo que escalar a múltiples sitios en la nube requiere cambios mínimos:

```mermaid
flowchart LR
    SCH["Cloud Scheduler\n(Cron semanal/diario)"] --> JOB["Cloud Run Jobs\n(Contenedor Python 3)"]
    SM["Secret Manager\n(API Key y WP App Password)"] --> JOB
    JOB <--> FS["Firestore\n(Estado multi-sitio)"]
    JOB --> WP["WordPress Sites\n(GET /wp-json/wp/v2/pages)"]
    JOB --> GEM["Gemini API / Vertex AI"]
    JOB --> GCS["Cloud Storage\n(Reportes Markdown)"]
```

- **Cloud Run Jobs:** empaqueta `agente_auditor.py`, `wp_extractor.py` y `guia_tono.md` en una imagen `python:3.12-slim` (sin servidor encendido 24/7; solo pagas por los segundos de ejecución).
- **Secret Manager:** almacena `GEMINI_API_KEY`, `WP_URL`, `WP_USER` y `WP_APP_PASSWORD` e inyéctalos como variables de entorno en el Job (ya compatibles sin modificar la lógica de autenticación).
- **Firestore:** reemplaza `estado_monitoreo.json` usando documentos `sitios/{site_id}/paginas/{page_id}` para controlar `ultima_modificacion` de forma concurrente y multi-sitio.
- **Cloud Storage (GCS):** almacena los reportes generados en `gs://<tu-bucket>/<site_id>/reportes/<id>_<titulo>.md` para historial y consulta compartida.
- **Cloud Scheduler:** programa la ejecución automática semanal o diaria del Job de Cloud Run.

---

## 6. Seguridad y buenas prácticas

- **Solo lectura en WordPress:** prohibido añadir peticiones `POST`, `PUT`, `PATCH` o `DELETE` contra sitios WordPress.
- **Credenciales protegidas:** la API Key de Gemini se envía siempre en la cabecera HTTP `x-goog-api-key` (nunca en la URL) y los errores HTTP/red redactan automáticamente claves y contraseñas.
- **No versionar secretos:** mantén siempre `config.json` y `.env*` fuera de Git.
