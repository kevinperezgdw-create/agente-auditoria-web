"""Auditor editorial incremental para páginas de WordPress + Elementor.

Diseñado de forma modular usando únicamente la librería estándar de Python
para facilitar su futura integración con descarga de solo lectura (GET) desde
la REST API de WordPress (`/wp-json/wp/v2/pages`) y despliegue en Google Cloud.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from modulos.mapa_urls import generate_url_map
from modulos.seguridad import generate_security_report
from wp_extractor import resolve_site_dir, sync_wp_pages, validate_site_name

DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_DELAY = 4.0
DEFAULT_TIMEOUT = 120
DEFAULT_SUMMARY_TIMEOUT = 180
RETRYABLE_HTTP_CODES = (429, 503)
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE = 3.0
KEY_HEADER = "x-goog-api-key"

REPORT_FILENAME_RE = re.compile(r"^(\d+)_(.+)$")
ARCHIVE_FILENAME_RE = re.compile(r"^(\d+)_v(\d+)_(\d{4}-\d{2}-\d{2})\.md$", re.IGNORECASE)
MANUAL_REVIEW_RE = re.compile(r"revisi[oó]n\s+manual", re.IGNORECASE)
VERIFICATION_SECTION_RE = re.compile(r"###\s*0\.\s*Verificaci[oó]n\s+de\s+correcciones\b", re.IGNORECASE)
HISTORY_DIR_NAME = "historial"
BASELINE_DIR_NAME = "linea_base"

SECTION_PATTERNS = (
    ("1. Diagnóstico general", re.compile(r"###\s*1\.\s*Diagn[oó]stico\b", re.IGNORECASE)),
    ("2. Tabla comparativa", re.compile(r"###\s*2\.\s*Tabla\s+comparativa\b", re.IGNORECASE)),
    ("3. Ajustes SEO en Elementor", re.compile(r"###\s*3\.\s*Ajustes\b", re.IGNORECASE)),
)

SUMMARY_SECTION_PATTERNS = (
    ("Prioridad Alta", re.compile(r"Prioridad\s+Alta", re.IGNORECASE)),
    ("Prioridad Media", re.compile(r"Prioridad\s+Media", re.IGNORECASE)),
    ("Prioridad Baja / SEO", re.compile(r"Prioridad\s+Baja|SEO|Elementor", re.IGNORECASE)),
    ("Revisión manual", re.compile(r"Revisi[oó]n\s+manual", re.IGNORECASE)),
)


# ---------------------------------------------------------------------------
# Configuración y autenticación (Gemini AI Studio / Vertex AI Express Mode)
# ---------------------------------------------------------------------------

def load_api_key(config_path: Path) -> str:
    """Obtiene la clave de API desde GEMINI_API_KEY o config.json sin exponerla."""
    env_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key

    if not config_path.exists():
        raise FileNotFoundError(
            f"No se encontró la variable GEMINI_API_KEY ni el archivo {config_path}."
        )

    data = json.loads(config_path.read_text(encoding="utf-8-sig"))
    file_key = str(data.get("gemini_api_key", "")).strip()
    if not file_key:
        raise ValueError(
            f"La clave 'gemini_api_key' en {config_path} está vacía o no existe."
        )
    return file_key


def resolve_providers(api_key: str, provider_mode: str = "auto") -> list[str]:
    """Resuelve la lista ordenada de proveedores a intentar."""
    if provider_mode != "auto":
        return [provider_mode]
    if api_key.startswith("AQ."):
        return ["ai_studio", "vertex_express"]
    return ["ai_studio"]


def build_endpoint(provider: str, model: str) -> str:
    """Construye el endpoint REST sin incluir la clave en la URL."""
    if provider == "vertex_express":
        return (
            f"https://aiplatform.googleapis.com/v1/publishers/google/"
            f"models/{model}:generateContent"
        )
    return (
        f"https://generativelanguage.googleapis.com/v1beta/"
        f"models/{model}:generateContent"
    )


# ---------------------------------------------------------------------------
# Carga de datos y estado de monitoreo (frontera extensible para WP REST API)
# ---------------------------------------------------------------------------

def load_tone_guide(path: Path) -> str:
    """Lee guia_tono.md en UTF-8 tolerando BOM."""
    if not path.exists():
        raise FileNotFoundError(f"No se encontró la guía de tono: {path}")
    return path.read_text(encoding="utf-8-sig").strip()


def load_pages(
    path: Path,
    sync: bool = False,
    config_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Carga las páginas normalizadas desde JSON o sincroniza desde WordPress (GET)."""
    if sync:
        return sync_wp_pages(
            config_path=config_path or Path("config.json"),
            output_path=path,
        )
    if not path.exists():
        raise FileNotFoundError(f"No se encontró el archivo de páginas: {path}")
    pages = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(pages, list):
        raise ValueError(f"Se esperaba una lista de páginas en {path}.")
    return pages


def load_monitoring_state(path: Path) -> dict[str, Any]:
    """Carga estado_monitoreo.json o inicializa una estructura vacía."""
    if not path.exists():
        return {"ultima_ejecucion": None, "paginas": {}}
    state = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(state, dict):
        return {"ultima_ejecucion": None, "paginas": {}}
    state.setdefault("ultima_ejecucion", None)
    state.setdefault("paginas", {})
    return state


def init_site(site: str, root_dir: Path | None = None) -> int:
    """Crea la estructura sitios/<nombre>/ copiando config.example.json y guia_tono.md."""
    base_root = root_dir if root_dir is not None else Path(".")
    site_name = validate_site_name(site)
    site_dir = resolve_site_dir(site_name, base_root)

    config_template = base_root / "config.example.json"
    tone_template = base_root / "guia_tono.md"
    if not config_template.is_file():
        raise FileNotFoundError(f"No se encontró la plantilla: {config_template}")
    if not tone_template.is_file():
        raise FileNotFoundError(f"No se encontró la plantilla: {tone_template}")

    site_dir.mkdir(parents=True, exist_ok=True)
    target_config = site_dir / "config.json"
    target_tone = site_dir / "guia_tono.md"

    if target_config.exists():
        print(f"Se conserva existente: {target_config}")
    else:
        shutil.copy2(config_template, target_config)
        print(f"Creado: {target_config} (desde {config_template})")

    if target_tone.exists():
        print(f"Se conserva existente: {target_tone}")
    else:
        shutil.copy2(tone_template, target_tone)
        print(f"Creado: {target_tone} (desde {tone_template})")

    print(
        f"\nSitio '{site_name}' listo en {site_dir}.\n"
        f"Siguientes pasos:\n"
        f"  1. Completa credenciales en {target_config} (o usa variables GEMINI_API_KEY / WP_*).\n"
        f"  2. Personaliza {target_tone} con la voz de marca del sitio.\n"
        f"  3. Ejecuta: python agente_auditor.py --site {site_name} --sync --incremental --dry-run"
    )
    return 0


def save_monitoring_state(path: Path, state: dict[str, Any]) -> None:
    """Guarda estado_monitoreo.json en UTF-8 sin BOM."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def select_pages(
    pages: list[dict[str, Any]],
    state: dict[str, Any],
    ids: list[int] | None = None,
    incremental: bool = False,
) -> list[tuple[dict[str, Any], str]]:
    """Selecciona qué páginas auditar y el motivo de selección."""
    if ids:
        id_set = set(ids)
        return [(p, "id_solicitado") for p in pages if p.get("id") in id_set]

    if incremental:
        registered = state.get("paginas", {})
        selected: list[tuple[dict[str, Any], str]] = []
        for page in pages:
            page_id = str(page.get("id"))
            current_mod = page.get("ultima_modificacion")
            prev = registered.get(page_id)
            if prev is None:
                selected.append((page, "nueva"))
            elif prev.get("ultima_modificacion") != current_mod:
                selected.append((page, "modificada"))
        return selected

    return [(p, "completa") for p in pages]


# ---------------------------------------------------------------------------
# Construcción de prompt y cliente HTTP Gemini / Vertex AI Express
# ---------------------------------------------------------------------------

def format_page_blocks(bloques: list[dict[str, Any]]) -> str:
    """Formatea los bloques extraídos de una página para el prompt editorial."""
    lines: list[str] = []
    for bloque in bloques:
        tipo = str(bloque.get("tipo", "texto")).upper()
        texto = str(bloque.get("texto", "")).strip()
        if texto:
            lines.append(f"[{tipo}] {texto}")
    return "\n".join(lines)


def build_audit_prompt(
    guia_tono: str,
    page: dict[str, Any],
    previous_report: str | None = None,
    next_version: int = 1,
) -> str:
    """Genera el prompt estricto de auditoría (o reauditoría comparativa si hay reporte previo)."""
    titulo = page.get("titulo", "")
    page_id = page.get("id", "")
    url = page.get("url", "")
    ultima_mod = page.get("ultima_modificacion", "")
    contenido_texto = format_page_blocks(page.get("bloques", []))

    if previous_report:
        comparative_intro = f"""=== REPORTE DE AUDITORÍA ANTERIOR (PARA VERIFICACIÓN) ===
{previous_report.strip()}

=== MODO AUDITORÍA COMPARATIVA (VERSIÓN v{next_version}) ===
Compara cada hallazgo previo (tenga o no código `H-XX`) contra el contenido y etiquetas HTML actuales (`[H1]`, `[H2]`, `[H3]`, `[P]`, `[LI]`, `[BOTON_CTA]`).
Incluye AL INICIO del reporte la sección `### 0. Verificación de correcciones (vs. versión anterior)` con una tabla Markdown de exactamente estas 4 columnas:
| Código | Hallazgo previo | Estado | Evidencia actual |
Clasifica cada punto ÚNICAMENTE con uno de estos 4 estados:
- `✅ Corregido`
- `⚠️ Parcial`
- `❌ Pendiente`
- `🆕 Nuevo` (para errores o hallazgos nuevos que no estaban en el reporte anterior)

"""
        verification_format = """### 0. Verificación de correcciones (vs. versión anterior)
| Código | Hallazgo previo | Estado | Evidencia actual |
| :--- | :--- | :--- | :--- |
(Una fila por cada hallazgo previo verificado más cualquier hallazgo nuevo.)

"""
    else:
        comparative_intro = ""
        verification_format = ""

    return f"""Eres un auditor editorial y especialista en SEO para WordPress y Elementor.
Tu tarea es auditar el contenido de la siguiente página siguiendo estrictamente la Guía de Tono y Estilo proporcionada.

=== GUÍA DE TONO Y ESTILO ===
{guia_tono}

=== PÁGINA A AUDITAR ===
Título: {titulo}
ID: {page_id}
URL: {url}
Última modificación: {ultima_mod}
Versión del reporte: v{next_version}

Contenido extraído:
{contenido_texto}

{comparative_intro}=== REGLAS DE AUDITORÍA ===
- No inventes datos institucionales, cifras, nombres propios ni testimonios reales.
- No modifiques términos protegidos definidos en la Guía de Tono, referentes técnicos o institucionales, normas legales ni fechas históricas sin marcarlos explícitamente como [Revisión manual].
- Detecta y señala errores ortográficos, palabras incompletas, texto repetido o placeholder, cambios bruscos de registro o mezclas de tratamiento (tú/usted/vos) y discordancias gramaticales.
- Verifica que el uso de los términos propios, gentilicios, lemas o eslóganes definidos en la Guía de Tono sea consistente cuando aplique.
- Evalúa la jerarquía HTML actual (debe existir un único H1 por página, H2 para secciones principales, H3 para tarjetas o subtítulos y P para párrafos).
- Asigna códigos cortos consecutivos (`H-01`, `H-02`, `H-03`...) a cada hallazgo editorial en la columna `Sección / Bloque` (ej. `H-01 — Hero`) y continúa la numeración consecutiva en los ajustes SEO de la sección 3 (ej. `- [H-05] Cambiar H2 a H1...`).

=== FORMATO OBLIGATORIO DE SALIDA (en Markdown) ===
## Reporte de Auditoría: {titulo} (ID: {page_id})

{verification_format}### 1. Diagnóstico general
- Alineación con la voz de marca.
- Errores críticos encontrados (ortografía, texto placeholder/repetido, datos desactualizados, mezclas de tú/usted).

### 2. Tabla comparativa de mejoras editoriales
Tabla Markdown con exactamente las columnas:
| Sección / Bloque | Texto original | Propuesta mejorada | Motivo del cambio |
(Incluye únicamente los bloques que requieran corrección o mejora real, iniciando `Sección / Bloque` con `H-01`, `H-02`, etc.; no modifiques datos legales o fechas históricas sin marcarlos como [Revisión manual].)

### 3. Ajustes de estructura y jerarquía en Elementor (SEO)
Lista concreta de ajustes de etiquetas HTML (H1, H2, H3, P) con código consecutivo (`[H-XX]`) para mejorar la jerarquía, semántica y legibilidad.
"""


def _sanitize_error_detail(raw_text: str, api_key: str) -> str:
    """Elimina cualquier posible aparición accidental de la clave y recorta el mensaje."""
    cleaned = raw_text
    if api_key:
        cleaned = cleaned.replace(api_key, "[REDACTADO]")
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            err = parsed.get("error", {})
            if isinstance(err, dict):
                status = err.get("status", "")
                msg = err.get("message", "")
                cleaned = f"{status}: {msg}".strip(": ")
    except json.JSONDecodeError:
        pass
    cleaned = " ".join(cleaned.split())
    return cleaned[:400]


def _parse_retry_after(headers: Any, default_wait: float) -> float:
    """Obtiene la espera recomendada desde Retry-After si es numérica y válida."""
    if headers is not None:
        raw = headers.get("Retry-After")
        if raw is not None:
            try:
                value = float(str(raw).strip())
                if value > 0:
                    return min(value, 60.0)
            except ValueError:
                pass
    return min(default_wait, 60.0)


def call_gemini_api(
    prompt: str,
    api_key: str,
    model: str = DEFAULT_MODEL,
    timeout: int = DEFAULT_TIMEOUT,
    provider_mode: str = "auto",
    max_retries: int = DEFAULT_MAX_RETRIES,
    backoff_base: float = DEFAULT_BACKOFF_BASE,
) -> tuple[str, str]:
    """Envía el prompt a Gemini API (AI Studio) o Vertex AI Express usando x-goog-api-key."""
    providers = resolve_providers(api_key, provider_mode)

    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [{"text": prompt}],
            }
        ],
        "generationConfig": {
            "temperature": 0.2,
        },
    }
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    last_error: RuntimeError | None = None
    for idx, provider in enumerate(providers):
        endpoint = build_endpoint(provider, model)

        for attempt in range(max_retries + 1):
            request = urllib.request.Request(
                url=endpoint,
                data=body_bytes,
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    KEY_HEADER: api_key,
                },
                method="POST",
            )

            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    raw_body = response.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                detail = _sanitize_error_detail(
                    exc.read().decode("utf-8", errors="replace"),
                    api_key,
                )
                last_error = RuntimeError(
                    f"Error HTTP {exc.code} desde {provider} ({endpoint}): {detail}"
                )
                if exc.code in RETRYABLE_HTTP_CODES and attempt < max_retries:
                    wait_s = _parse_retry_after(
                        exc.headers,
                        backoff_base * (2 ** attempt),
                    )
                    print(
                        f"  HTTP {exc.code} desde {provider} "
                        f"(intento {attempt + 1}/{max_retries + 1}). "
                        f"Reintentando en {wait_s:.1f}s..."
                    )
                    time.sleep(wait_s)
                    continue
                if exc.code in (401, 403) and idx < len(providers) - 1:
                    break
                raise last_error from None
            except urllib.error.URLError as exc:
                reason = _sanitize_error_detail(str(exc.reason), api_key)
                raise RuntimeError(
                    f"Error de red al consultar {provider}: {reason}"
                ) from None

            data = json.loads(raw_body)
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError(
                    f"La respuesta de {provider} no incluyó candidatos."
                )

            parts = candidates[0].get("content", {}).get("parts", [])
            text_chunks = [
                p.get("text", "")
                for p in parts
                if isinstance(p, dict) and p.get("text") and not p.get("thought")
            ]
            text = "".join(text_chunks).strip()
            if not text:
                raise RuntimeError(
                    f"La respuesta de {provider} llegó sin contenido textual."
                )
            return text, provider

    raise last_error or RuntimeError("No fue posible consultar ningún proveedor.")


# ---------------------------------------------------------------------------
# Validación y escritura de reportes UTF-8 sin BOM
# ---------------------------------------------------------------------------

def sanitize_filename(title: str) -> str:
    """Elimina caracteres inválidos en nombres de archivo conservando espacios."""
    return re.sub(r'[\\/:*?"<>|]', "", title).strip()


def validate_report_markdown(text: str, comparative: bool = False) -> list[str]:
    """Valida estructura mínima de 3 secciones (y verificación en modo comparativo)."""
    issues: list[str] = []
    if not text.strip():
        issues.append("El reporte está vacío.")
        return issues
    if "\ufffd" in text:
        issues.append("Contiene carácter de reemplazo Unicode (\\ufffd).")
    if comparative and not VERIFICATION_SECTION_RE.search(text):
        issues.append("Falta la sección comparativa: 0. Verificación de correcciones.")
    for label, pattern in SECTION_PATTERNS:
        if not pattern.search(text):
            issues.append(f"Falta la sección obligatoria: {label}.")
    return issues


# ---------------------------------------------------------------------------
# Línea base inmutable, archivado de versiones y métricas de verificación
# ---------------------------------------------------------------------------

def get_baseline_dir(base_dir: Path) -> Path:
    """Devuelve la ruta historial/linea_base del sitio."""
    return base_dir / HISTORY_DIR_NAME / BASELINE_DIR_NAME


def baseline_exists(base_dir: Path) -> bool:
    """Indica si ya existe una línea base congelada para el sitio."""
    bdir = get_baseline_dir(base_dir)
    if (bdir / "metadatos.json").is_file():
        return True
    if (bdir / "resumen_ejecutivo_sitio.md").is_file():
        return True
    brep = bdir / "reportes"
    return brep.is_dir() and any(brep.glob("*.md"))


def freeze_baseline(
    base_dir: Path,
    output_dir: Path,
    summary_file: Path,
    dry_run: bool = False,
) -> int:
    """Congela los reportes actuales y resumen en historial/linea_base/ sin sobrescribir."""
    bdir = get_baseline_dir(base_dir)
    if baseline_exists(base_dir):
        print(f"Línea base inmutable ya existe en {bdir}; no se modificó.")
        return 0

    reports = list_report_files(output_dir)
    has_summary = summary_file.is_file()
    if not reports and not has_summary:
        print(
            f"No se encontraron reportes en {output_dir} ni resumen en {summary_file}; "
            "no se creó línea base."
        )
        return 0

    if dry_run:
        res_txt = "sí" if has_summary else "no"
        print(
            f"Línea base (--dry-run): se congelarían {len(reports)} reporte(s) "
            f"(incluye resumen ejecutivo: {res_txt}) en {bdir}. No se escribieron archivos."
        )
        return 0

    if reports:
        brep_dir = bdir / "reportes"
        brep_dir.mkdir(parents=True, exist_ok=True)
        for rep in reports:
            shutil.copy2(rep, brep_dir / rep.name)
    else:
        bdir.mkdir(parents=True, exist_ok=True)

    if has_summary:
        shutil.copy2(summary_file, bdir / "resumen_ejecutivo_sitio.md")

    now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    meta = {
        "fecha_congelacion": now_iso,
        "version_base": 1,
        "total_reportes": len(reports),
        "incluye_resumen": has_summary,
    }
    (bdir / "metadatos.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(
        f"OK -> Línea base inmutable congelada en {bdir} "
        f"({len(reports)} reporte(s), resumen={'sí' if has_summary else 'no'})."
    )
    return 0


def find_existing_report(
    output_dir: Path,
    page: dict[str, Any],
    prev_state: dict[str, Any] | None,
) -> Path | None:
    """Localiza el reporte vigente previo para una página si existe en disco."""
    page_id = page.get("id")
    nombre_limpio = sanitize_filename(str(page.get("titulo", "sin_titulo")))
    expected = output_dir / f"{page_id}_{nombre_limpio}.md"
    if expected.is_file():
        return expected

    if isinstance(prev_state, dict):
        rel = str(prev_state.get("archivo_reporte", "")).strip()
        if rel:
            candidate = output_dir.parent / rel
            if candidate.is_file():
                return candidate
            alt = output_dir / Path(rel).name
            if alt.is_file():
                return alt

    if output_dir.is_dir() and page_id is not None:
        matches = sorted(output_dir.glob(f"{page_id}_*.md"))
        if matches:
            return matches[0]
    return None


def get_highest_archived_version(base_dir: Path, page_id: int | str) -> int:
    """Devuelve el número de versión más alto archivado en historial/reportes/."""
    archive_dir = base_dir / HISTORY_DIR_NAME / "reportes"
    if not archive_dir.is_dir():
        return 0
    pid_str = str(page_id)
    highest = 0
    for path in archive_dir.glob("*.md"):
        m = ARCHIVE_FILENAME_RE.match(path.name)
        if m and m.group(1) == pid_str:
            highest = max(highest, int(m.group(2)))
    return highest


def archive_previous_report(
    base_dir: Path,
    existing_report: Path,
    page_id: int | str,
    prev_version: int,
    prev_audit_iso: str | None = None,
) -> Path:
    """Archiva la versión anterior en historial/reportes/<id>_v<N>_<YYYY-MM-DD>.md."""
    archive_dir = base_dir / HISTORY_DIR_NAME / "reportes"
    archive_dir.mkdir(parents=True, exist_ok=True)

    date_str = ""
    if prev_audit_iso and len(prev_audit_iso) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", prev_audit_iso):
        date_str = prev_audit_iso[:10]
    else:
        ts = existing_report.stat().st_mtime
        date_str = datetime.fromtimestamp(ts, tz=timezone.utc).astimezone().strftime("%Y-%m-%d")

    version_num = max(1, int(prev_version))
    dest = archive_dir / f"{page_id}_v{version_num}_{date_str}.md"
    if dest.exists():
        version_num = max(version_num, get_highest_archived_version(base_dir, page_id)) + 1
        dest = archive_dir / f"{page_id}_v{version_num}_{date_str}.md"

    shutil.copy2(existing_report, dest)
    return dest


def parse_verification_counts(markdown_text: str) -> dict[str, int]:
    """Cuenta estados ✅ Corregido, ⚠️ Parcial, ❌ Pendiente y 🆕 Nuevo en la sección 0."""
    counts = {"corregidos": 0, "parciales": 0, "pendientes": 0, "nuevos": 0}
    match = VERIFICATION_SECTION_RE.search(markdown_text)
    if not match:
        return counts

    after = markdown_text[match.end():]
    next_sec = re.search(r"^###\s*1\.", after, re.MULTILINE)
    section_body = after[: next_sec.start()] if next_sec else after

    for line in section_body.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|") or stripped.count("|") < 3:
            continue
        if re.match(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?$", stripped):
            continue
        lower = stripped.lower()
        if "hallazgo previo" in lower and "estado" in lower:
            continue
        if "✅" in stripped or re.search(r"\bcorregido\b", lower):
            counts["corregidos"] += 1
        elif "⚠" in stripped or re.search(r"\bparcial\b", lower):
            counts["parciales"] += 1
        elif "❌" in stripped or re.search(r"\bpendiente\b", lower):
            counts["pendientes"] += 1
        elif "🆕" in stripped or re.search(r"\bnuevo\b", lower):
            counts["nuevos"] += 1

    return counts


def compute_progress_stats(state: dict[str, Any]) -> dict[str, Any]:
    """Calcula estadísticas globales de progreso de correcciones desde estado_monitoreo.json."""
    totals = {
        "corregidos": 0,
        "parciales": 0,
        "pendientes": 0,
        "nuevos": 0,
        "paginas_verificadas": 0,
        "porcentaje_resueltos": 0.0,
        "detalle_paginas": [],
    }
    for pid, info in sorted(state.get("paginas", {}).items(), key=lambda x: str(x[0])):
        if not isinstance(info, dict):
            continue
        ver = info.get("verificacion")
        if not isinstance(ver, dict):
            continue
        c = int(ver.get("corregidos", 0))
        pa = int(ver.get("parciales", 0))
        pe = int(ver.get("pendientes", 0))
        nu = int(ver.get("nuevos", 0))
        if (c + pa + pe + nu) == 0 and int(info.get("version", 1)) <= 1:
            continue
        totals["paginas_verificadas"] += 1
        totals["corregidos"] += c
        totals["parciales"] += pa
        totals["pendientes"] += pe
        totals["nuevos"] += nu
        totals["detalle_paginas"].append(
            {
                "id": info.get("id", pid),
                "titulo": info.get("titulo", f"ID {pid}"),
                "version": int(info.get("version", 1)),
                "corregidos": c,
                "parciales": pa,
                "pendientes": pe,
                "nuevos": nu,
            }
        )

    denom = totals["corregidos"] + totals["parciales"] + totals["pendientes"]
    if denom > 0:
        totals["porcentaje_resueltos"] = round((totals["corregidos"] / denom) * 100.0, 1)
    return totals


def save_report(report_dir: Path, page: dict[str, Any], markdown_text: str) -> Path:
    """Guarda el reporte en reportes/<id>_<titulo>.md en UTF-8 sin BOM."""
    report_dir.mkdir(parents=True, exist_ok=True)
    nombre_limpio = sanitize_filename(str(page.get("titulo", "sin_titulo")))
    output_path = report_dir / f"{page['id']}_{nombre_limpio}.md"
    output_path.write_text(
        markdown_text.rstrip() + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return output_path


def format_relative_path(path: Path, base_dir: Path | None = None) -> str:
    """Devuelve ruta relativa con separadores POSIX para estado_monitoreo.json."""
    reference = base_dir if base_dir is not None else Path.cwd()
    try:
        return path.resolve().relative_to(reference.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


# ---------------------------------------------------------------------------
# Consolidación automática de resumen_ejecutivo_sitio.md
# ---------------------------------------------------------------------------

def list_report_files(output_dir: Path) -> list[Path]:
    """Devuelve la lista ordenada de archivos Markdown en el directorio de reportes."""
    if not output_dir.is_dir():
        return []
    return sorted(output_dir.glob("*.md"))


def collect_report_entries(
    output_dir: Path,
    state: dict[str, Any],
) -> list[dict[str, Any]]:
    """Recopila metadatos y contenido de los reportes individuales existentes."""
    by_route: dict[str, dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for page_id, info in state.get("paginas", {}).items():
        if not isinstance(info, dict):
            continue
        by_id[str(page_id)] = info
        archivo = str(info.get("archivo_reporte", "")).replace("\\", "/").lstrip("/")
        if archivo:
            by_route[archivo] = info

    entries: list[dict[str, Any]] = []
    for file_path in list_report_files(output_dir):
        rel_route = f"reportes/{file_path.name}"
        encoded_link = f"reportes/{urllib.parse.quote(file_path.name)}"
        stem_match = REPORT_FILENAME_RE.match(file_path.stem)
        parsed_id = int(stem_match.group(1)) if stem_match else None
        parsed_title = stem_match.group(2).strip() if stem_match else file_path.stem

        meta = (
            by_route.get(rel_route)
            or (by_id.get(str(parsed_id)) if parsed_id is not None else None)
            or {}
        )
        contenido = file_path.read_text(encoding="utf-8-sig").strip()
        entries.append(
            {
                "id": meta.get("id", parsed_id),
                "titulo": meta.get("titulo") or parsed_title,
                "url": meta.get("url", ""),
                "ultima_modificacion": meta.get("ultima_modificacion"),
                "ultima_auditoria": meta.get("ultima_auditoria"),
                "modelo": meta.get("modelo", ""),
                "archivo": file_path.name,
                "ruta_relativa": rel_route,
                "enlace_markdown": f"[Ver reporte]({encoded_link})",
                "tiene_revision_manual": bool(MANUAL_REVIEW_RE.search(contenido)),
                "contenido": contenido,
            }
        )

    entries.sort(
        key=lambda item: (item["id"] is None, item["id"] or 0, str(item["titulo"]).lower())
    )
    return entries


def build_summary_prompt(
    reports: list[dict[str, Any]],
    tone_guide: str,
    site_label: str,
    model: str,
    progress_stats: dict[str, Any] | None = None,
) -> str:
    """Construye el prompt ejecutivo para consolidar los reportes del sitio."""
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d")

    stats = progress_stats or {"paginas_verificadas": 0}
    if stats.get("paginas_verificadas", 0) > 0:
        detail_lines = [
            f"  - ID {d['id']} ({d['titulo']}, v{d['version']}): "
            f"✅ {d['corregidos']} | ⚠️ {d['parciales']} | ❌ {d['pendientes']} | 🆕 {d['nuevos']}"
            for d in stats.get("detalle_paginas", [])
        ]
        progress_block = (
            f"Páginas con verificación comparativa: {stats['paginas_verificadas']}\n"
            f"Totales globales -> ✅ Corregidos: {stats['corregidos']} | "
            f"⚠️ Parciales: {stats['parciales']} | ❌ Pendientes: {stats['pendientes']} | "
            f"🆕 Nuevos: {stats['nuevos']}\n"
            f"Porcentaje de hallazgos resueltos: {stats['porcentaje_resueltos']}%\n"
            + "\n".join(detail_lines)
        )
    else:
        progress_block = "Línea base inicial (v1) — aún no hay reauditorías comparativas registradas."

    inventory_lines: list[str] = []
    report_sections: list[str] = []
    for item in reports:
        id_display = item["id"] if item["id"] is not None else "N/A"
        manual_flag = "sí" if item["tiene_revision_manual"] else "no"
        inventory_lines.append(
            f"- ID {id_display} | Página: {item['titulo']} | URL: {item['url'] or 'N/D'} | "
            f"Enlace exacto: {item['enlace_markdown']} | Incluye [Revisión manual]: {manual_flag}"
        )
        report_sections.append(
            f"=== REPORTE ID {id_display}: {item['titulo']} ===\n"
            f"URL: {item['url'] or 'N/D'}\n"
            f"Enlace exacto: {item['enlace_markdown']}\n"
            f"Última auditoría: {item.get('ultima_auditoria') or 'N/D'}\n\n"
            f"{item['contenido']}"
        )

    inventory_block = "\n".join(inventory_lines)
    reports_block = "\n\n".join(report_sections)
    tone_block = tone_guide.strip() if tone_guide.strip() else "(No se encontró guia_tono.md)"

    return f"""Eres un director editorial y especialista en SEO para WordPress y Elementor.
Tu tarea es consolidar un Resumen Ejecutivo priorizado del sitio **{site_label}** a partir únicamente de los {len(reports)} reportes individuales adjuntos y la Guía de Tono.

=== GUÍA DE TONO Y ESTILO (REFERENCIA) ===
{tone_block}

=== PROGRESO DE CORRECCIONES CALCULADO (USA ESTAS CIFRAS EXACTAS) ===
{progress_block}

=== INVENTARIO EXACTO DE REPORTES Y ENLACES (USA ESTOS ENLACES LITERALES) ===
{inventory_block}

=== REGLAS ESTRICTAS ===
- NO inventes hallazgos, páginas, cifras, URLs ni nombres propios que no estén en los reportes adjuntos.
- Conserva y consolida TODOS los elementos marcados con `[Revisión manual]`.
- En la matriz rápida de cobertura, incluye exactamente los {len(reports)} reportes usando el enlace Markdown literal proporcionado (`[Ver reporte](reportes/...)`), sin modificar la codificación `%20` ni los nombres de archivo, para que funcione la navegación interna del visor web.
- Mantén un tono ejecutivo, claro, accionable y directo en español.

=== FORMATO OBLIGATORIO DE SALIDA (en Markdown) ===
# Resumen Ejecutivo de Auditoría Editorial — {site_label}

Consolidación priorizada de los **{len(reports)} reportes individuales** del sitio (referencia de voz: [guia_tono.md](guia_tono.md)).

## Progreso de Correcciones
Incluye los totales exactos suministrados (`✅ Corregidos`, `⚠️ Parciales`, `❌ Pendientes`, `🆕 Nuevos` y `%` de hallazgos resueltos). Si es línea base inicial (v1), indícalo claramente.

## 1. Cobertura e indicadores generales
- **Páginas incluidas en este resumen:** **{len(reports)}**
- **Fecha de consolidación:** {today}
- **Modelo utilizado:** `{model}`
- **Integridad:** auditoría de solo lectura (`GET`) en WordPress sin modificar `guia_tono.md`.

### Matriz rápida de cobertura
| ID | Página | Reporte | Prioridad máxima | Hallazgo principal |
| :--- | :--- | :--- | :--- | :--- |
(Una fila por cada uno de los {len(reports)} reportes, usando exactamente `[Ver reporte](reportes/...)` en la columna `Reporte`.)

## 2. Prioridad Alta — Acción inmediata
Agrupa hallazgos críticos detectados en los reportes (bloques duplicados o texto placeholder, spam o contenido inyectado, fechas anacrónicas, contradicciones y errores ortográficos visibles). Si alguna subcategoría no aplica, indícalo brevemente sin inventar errores.

## 3. Prioridad Media — Coherencia editorial y conversión
Agrupa mejoras de consistencia de tratamiento (`tú`/`usted`/`vos`) según `guia_tono.md`, voz de marca, claridad/escaneabilidad y botones CTA.

## 4. Prioridad Baja / Estructural — SEO y jerarquía en Elementor
Resume patrones transversales de `H1`/`H2`/`H3`/`P` detectados e incluye un checklist reutilizable de Elementor.

## 5. Consolidado de `[Revisión manual]` y orden recomendado de corrección
Lista consolidada de todos los puntos marcados como `[Revisión manual]` (agrupados por página/tema) y un orden práctico de corrección por fases o sprints.

=== REPORTES INDIVIDUALES ===
{reports_block}
"""


def validate_summary_markdown(text: str) -> list[str]:
    """Valida estructura mínima del resumen ejecutivo y ausencia de caracteres rotos."""
    issues: list[str] = []
    if not text.strip():
        issues.append("El resumen ejecutivo está vacío.")
        return issues
    if "\ufffd" in text:
        issues.append("Contiene carácter de reemplazo Unicode (\\ufffd).")
    for label, pattern in SUMMARY_SECTION_PATTERNS:
        if not pattern.search(text):
            issues.append(f"Falta la sección obligatoria: {label}.")
    return issues


def save_summary(summary_file: Path, markdown_text: str) -> Path:
    """Guarda resumen_ejecutivo_sitio.md en UTF-8 sin BOM."""
    summary_file.parent.mkdir(parents=True, exist_ok=True)
    summary_file.write_text(
        markdown_text.rstrip() + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return summary_file


def generate_executive_summary(
    output_dir: Path,
    summary_file: Path,
    tone_file: Path,
    state_file: Path,
    config_file: Path,
    model: str = DEFAULT_MODEL,
    provider_mode: str = "auto",
    dry_run: bool = False,
    site_name: str | None = None,
    timeout: int = DEFAULT_SUMMARY_TIMEOUT,
) -> int:
    """Consolida los reportes existentes en resumen_ejecutivo_sitio.md usando Gemini."""
    state = load_monitoring_state(state_file)
    reports = collect_report_entries(output_dir, state)
    if not reports:
        print(
            f"No se encontraron reportes Markdown en {output_dir}; "
            "no se generó resumen ejecutivo."
        )
        return 0

    if dry_run:
        print(
            f"Resumen ejecutivo (--dry-run): se consolidarían {len(reports)} "
            f"reporte(s) desde {output_dir} en {summary_file}. "
            "No se llamó a la API ni se modificaron archivos."
        )
        return 0

    if tone_file.is_file():
        tone_guide = load_tone_guide(tone_file)
    else:
        print(f"ADVERTENCIA: No se encontró {tone_file}; se consolidará sin guía de tono.")
        tone_guide = ""

    site_label = site_name.strip() if site_name and site_name.strip() else Path.cwd().name
    api_key = load_api_key(config_file)
    providers = resolve_providers(api_key, provider_mode)
    print(
        f"Generando resumen ejecutivo de {len(reports)} reporte(s) -> {summary_file} "
        f"(proveedores: {' -> '.join(providers)} | modelo: {model})..."
    )

    progress_stats = compute_progress_stats(state)
    prompt = build_summary_prompt(
        reports,
        tone_guide,
        site_label,
        model,
        progress_stats=progress_stats,
    )
    summary_text, used_provider = call_gemini_api(
        prompt=prompt,
        api_key=api_key,
        model=model,
        timeout=max(timeout, DEFAULT_TIMEOUT),
        provider_mode=provider_mode,
    )
    issues = validate_summary_markdown(summary_text)
    saved_path = save_summary(summary_file, summary_text)

    if issues:
        print(
            f"  ADVERTENCIA -> Resumen guardado en {saved_path}, "
            f"pero falló la validación: {'; '.join(issues)}"
        )
        return 1

    print(f"  OK ({used_provider}) -> Resumen ejecutivo guardado en {saved_path}")
    return 0


# ---------------------------------------------------------------------------
# Orquestador principal y CLI
# ---------------------------------------------------------------------------

def run_audit(
    pages_file: Path,
    tone_file: Path,
    state_file: Path,
    config_file: Path,
    output_dir: Path,
    model: str = DEFAULT_MODEL,
    delay: float = DEFAULT_DELAY,
    ids: list[int] | None = None,
    incremental: bool = False,
    dry_run: bool = False,
    provider_mode: str = "auto",
    sync: bool = False,
    base_dir: Path | None = None,
    summary_file: Path | None = None,
    no_summary: bool = False,
    site_name: str | None = None,
) -> int:
    """Ejecuta la selección y auditoría editorial según el modo solicitado."""
    resolved_base = base_dir if base_dir is not None else Path(".")
    resolved_summary = (
        summary_file
        if summary_file is not None
        else resolved_base / "resumen_ejecutivo_sitio.md"
    )

    pages = load_pages(pages_file, sync=sync, config_path=config_file)
    state = load_monitoring_state(state_file)
    selected = select_pages(pages, state, ids=ids, incremental=incremental)

    if not selected:
        print("No hay páginas pendientes para auditar.")
        if not no_summary and not resolved_summary.exists():
            existing_reports = list_report_files(output_dir)
            if existing_reports:
                if dry_run:
                    print(
                        f"Resumen ejecutivo (--dry-run): {resolved_summary} aún no existe; "
                        f"en ejecución real se consolidarían {len(existing_reports)} reporte(s) "
                        f"desde {output_dir}."
                    )
                    return 0
                try:
                    return generate_executive_summary(
                        output_dir=output_dir,
                        summary_file=resolved_summary,
                        tone_file=tone_file,
                        state_file=state_file,
                        config_file=config_file,
                        model=model,
                        provider_mode=provider_mode,
                        dry_run=False,
                        site_name=site_name,
                    )
                except Exception as exc:  # noqa: BLE001 - reporta error limpio sin exponer clave
                    print(f"ERROR al generar resumen ejecutivo: {exc}")
                    return 1
        return 0

    print(f"Páginas seleccionadas: {len(selected)} (total en inventario: {len(pages)})")
    for page, reason in selected:
        print(
            f"  - [{page['id']}] {page['titulo']} | motivo={reason} | "
            f"ultima_modificacion={page.get('ultima_modificacion')}"
        )

    if dry_run:
        print("Modo --dry-run activo: no se llamó a la API ni se modificaron archivos.")
        if not no_summary:
            existing_count = len(list_report_files(output_dir))
            print(
                f"Resumen ejecutivo (--dry-run): al finalizar en ejecución real se "
                f"consolidaría {resolved_summary} (reportes actuales en disco: "
                f"{existing_count}; páginas seleccionadas: {len(selected)})."
            )
        return 0

    guia_tono = load_tone_guide(tone_file)
    api_key = load_api_key(config_file)
    providers = resolve_providers(api_key, provider_mode)
    print(f"Proveedores en orden: {' -> '.join(providers)} | modelo: {model}")

    failures = 0
    updated_count = 0

    for idx, (page, _reason) in enumerate(selected):
        page_id = str(page["id"])
        titulo = page.get("titulo", "")
        print(f"Auditando [{page_id}] {titulo}...")

        try:
            prev_state = state.get("paginas", {}).get(page_id)
            existing_report = find_existing_report(output_dir, page, prev_state)
            previous_report_text: str | None = None
            prev_version = 0
            next_version = 1
            if existing_report is not None:
                previous_report_text = existing_report.read_text(encoding="utf-8-sig").strip()
                archived_max = get_highest_archived_version(resolved_base, page["id"])
                state_ver = int(prev_state.get("version", 1)) if isinstance(prev_state, dict) else 1
                prev_version = max(1, state_ver, archived_max)
                next_version = prev_version + 1
                print(
                    f"  Modo auditoría comparativa (v{prev_version} -> v{next_version}) "
                    f"usando {existing_report.name}."
                )

            prompt = build_audit_prompt(
                guia_tono,
                page,
                previous_report=previous_report_text,
                next_version=next_version,
            )
            report_text, used_provider = call_gemini_api(
                prompt=prompt,
                api_key=api_key,
                model=model,
                provider_mode=provider_mode,
            )
            is_comparative = bool(previous_report_text)
            issues = validate_report_markdown(report_text, comparative=is_comparative)

            if existing_report is not None:
                prev_iso = prev_state.get("ultima_auditoria") if isinstance(prev_state, dict) else None
                archived_path = archive_previous_report(
                    base_dir=resolved_base,
                    existing_report=existing_report,
                    page_id=page["id"],
                    prev_version=prev_version,
                    prev_audit_iso=prev_iso,
                )
                print(f"  Versión anterior archivada en {archived_path}")

            output_path = save_report(output_dir, page, report_text)
            if (
                existing_report is not None
                and existing_report.resolve() != output_path.resolve()
                and existing_report.exists()
            ):
                existing_report.unlink()

            if issues:
                failures += 1
                print(
                    f"  ADVERTENCIA -> Reporte guardado en {output_path}, "
                    f"pero falló la validación: {'; '.join(issues)}"
                )
            else:
                now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
                state["ultima_ejecucion"] = now_iso
                page_record: dict[str, Any] = {
                    "id": page["id"],
                    "titulo": titulo,
                    "url": page.get("url", ""),
                    "ultima_modificacion": page.get("ultima_modificacion"),
                    "ultima_auditoria": now_iso,
                    "archivo_reporte": format_relative_path(output_path, base_dir=base_dir),
                    "modelo": model,
                    "version": next_version,
                }
                if is_comparative:
                    page_record["verificacion"] = parse_verification_counts(report_text)
                state.setdefault("paginas", {})[page_id] = page_record
                save_monitoring_state(state_file, state)
                updated_count += 1
                print(f"  OK ({used_provider}, v{next_version}) -> Guardado en {output_path}")
        except Exception as exc:  # noqa: BLE001 - reporta error limpio sin exponer clave
            failures += 1
            print(f"  ERROR al auditar [{page_id}] {titulo}: {exc}")

        if idx < len(selected) - 1 and delay > 0:
            time.sleep(delay)

    print(
        f"\nProceso finalizado. Exitosas: {updated_count} | "
        f"Con error/advertencia: {failures}."
    )

    summary_rc = 0
    should_summarize = not no_summary and (
        updated_count > 0
        or (not resolved_summary.exists() and bool(list_report_files(output_dir)))
    )
    if should_summarize:
        try:
            summary_rc = generate_executive_summary(
                output_dir=output_dir,
                summary_file=resolved_summary,
                tone_file=tone_file,
                state_file=state_file,
                config_file=config_file,
                model=model,
                provider_mode=provider_mode,
                dry_run=False,
                site_name=site_name,
            )
        except Exception as exc:  # noqa: BLE001 - reporta error limpio sin exponer clave
            summary_rc = 1
            print(f"ERROR al generar resumen ejecutivo: {exc}")

    if summary_rc == 0 and should_summarize and not baseline_exists(resolved_base):
        if list_report_files(output_dir):
            freeze_baseline(resolved_base, output_dir, resolved_summary, dry_run=False)

    return 1 if (failures or summary_rc != 0) else 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Auditor editorial incremental para WordPress + Elementor."
    )
    parser.add_argument(
        "--ids",
        nargs="*",
        type=int,
        default=None,
        help="Lista de IDs específicos a auditar (ej. --ids 4739).",
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Sincroniza y limpia páginas publicadas desde WordPress (solo lectura GET) antes de auditar.",
    )
    parser.add_argument(
        "--incremental",
        action="store_true",
        help="Audita solo páginas nuevas o con ultima_modificacion distinta.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Muestra las páginas seleccionadas sin llamar a la API ni escribir archivos.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Modelo Gemini a utilizar (por defecto: {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--provider",
        choices=("auto", "ai_studio", "vertex_express"),
        default="auto",
        help="Proveedor API: 'auto' prueba ai_studio y cae a vertex_express si clave AQ. recibe 401/403.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help=f"Segundos de espera entre páginas (por defecto: {DEFAULT_DELAY}).",
    )
    parser.add_argument(
        "--site",
        default=None,
        help="Nombre del sitio dentro de sitios/<nombre>/ (si se omite, usa la raíz).",
    )
    parser.add_argument(
        "--init-site",
        default=None,
        help="Crea sitios/<nombre>/ copiando config.example.json -> config.json y guia_tono.md.",
    )
    parser.add_argument(
        "--pages-file",
        type=Path,
        default=None,
        help="Ruta del JSON de páginas normalizadas.",
    )
    parser.add_argument(
        "--tone-file",
        type=Path,
        default=None,
        help="Ruta de la guía de tono editorial.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=None,
        help="Ruta del archivo de estado incremental.",
    )
    parser.add_argument(
        "--config-file",
        type=Path,
        default=None,
        help="Ruta del archivo de configuración local (no versionado).",
    )
    summary_group = parser.add_mutually_exclusive_group()
    summary_group.add_argument(
        "--summary",
        action="store_true",
        help="Genera únicamente resumen_ejecutivo_sitio.md a partir de reportes/ sin re-auditar páginas.",
    )
    summary_group.add_argument(
        "--no-summary",
        action="store_true",
        help="Omite la generación automática de resumen_ejecutivo_sitio.md al finalizar la auditoría.",
    )
    parser.add_argument(
        "--url-map",
        action="store_true",
        help="Genera mapa_urls.md (100%% Python estándar, 0 consumo de Gemini).",
    )
    parser.add_argument(
        "--security",
        action="store_true",
        help="Ejecuta mapa_urls.md y genera reporte_seguridad.md (enlaces rotos, diff y consistencia con Gemini).",
    )
    parser.add_argument(
        "--freeze-baseline",
        action="store_true",
        help="Congela los reportes actuales y resumen_ejecutivo_sitio.md en historial/linea_base/ (inmutable).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directorio donde se guardan los reportes Markdown.",
    )
    parser.add_argument(
        "--summary-file",
        type=Path,
        default=None,
        help="Ruta de salida para resumen_ejecutivo_sitio.md.",
    )
    return parser.parse_args(argv)


def resolve_audit_paths(
    args: argparse.Namespace,
) -> tuple[Path, Path, Path, Path, Path, Path, Path]:
    """Resuelve rutas de trabajo según --site o la raíz del proyecto."""
    base_dir = resolve_site_dir(args.site)
    pages_file = args.pages_file if args.pages_file is not None else base_dir / "paginas_limpias.json"
    tone_file = args.tone_file if args.tone_file is not None else base_dir / "guia_tono.md"
    state_file = args.state_file if args.state_file is not None else base_dir / "estado_monitoreo.json"
    config_file = args.config_file if args.config_file is not None else base_dir / "config.json"
    output_dir = args.output_dir if args.output_dir is not None else base_dir / "reportes"
    summary_file = (
        args.summary_file
        if args.summary_file is not None
        else base_dir / "resumen_ejecutivo_sitio.md"
    )
    return base_dir, pages_file, tone_file, state_file, config_file, output_dir, summary_file


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass

    args = parse_args(argv)
    try:
        if args.init_site:
            return init_site(args.init_site)

        (
            base_dir,
            pages_file,
            tone_file,
            state_file,
            config_file,
            output_dir,
            summary_file,
        ) = resolve_audit_paths(args)

        if args.freeze_baseline:
            return freeze_baseline(
                base_dir=base_dir,
                output_dir=output_dir,
                summary_file=summary_file,
                dry_run=args.dry_run,
            )

        if args.url_map or args.security:
            if args.sync:
                load_pages(pages_file, sync=True, config_path=config_file)
            rc_map = generate_url_map(
                pages_file=pages_file,
                output_file=base_dir / "mapa_urls.md",
                site_name=args.site,
                dry_run=args.dry_run,
            )
            if args.security:
                prev_pages_file = pages_file.with_name(
                    f"{pages_file.stem}_prev{pages_file.suffix}"
                )
                rc_sec = generate_security_report(
                    pages_file=pages_file,
                    prev_pages_file=prev_pages_file,
                    output_file=base_dir / "reporte_seguridad.md",
                    config_file=config_file,
                    api_key_loader=load_api_key,
                    gemini_caller=call_gemini_api,
                    model=args.model,
                    provider_mode=args.provider,
                    site_name=args.site,
                    dry_run=args.dry_run,
                )
                return 1 if (rc_map or rc_sec) else 0
            return rc_map

        if args.summary:
            return generate_executive_summary(
                output_dir=output_dir,
                summary_file=summary_file,
                tone_file=tone_file,
                state_file=state_file,
                config_file=config_file,
                model=args.model,
                provider_mode=args.provider,
                dry_run=args.dry_run,
                site_name=args.site,
            )

        return run_audit(
            pages_file=pages_file,
            tone_file=tone_file,
            state_file=state_file,
            config_file=config_file,
            output_dir=output_dir,
            model=args.model,
            delay=args.delay,
            ids=args.ids,
            incremental=args.incremental,
            dry_run=args.dry_run,
            provider_mode=args.provider,
            sync=args.sync,
            base_dir=base_dir,
            summary_file=summary_file,
            no_summary=args.no_summary,
            site_name=args.site,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR fatal: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
