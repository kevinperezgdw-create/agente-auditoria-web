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
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from wp_extractor import resolve_site_dir, sync_wp_pages, validate_site_name

DEFAULT_MODEL = "gemini-3.5-flash-lite"
DEFAULT_DELAY = 4.0
DEFAULT_TIMEOUT = 120
KEY_HEADER = "x-goog-api-key"

SECTION_PATTERNS = (
    ("1. Diagnóstico general", re.compile(r"###\s*1\.\s*Diagn[oó]stico\b", re.IGNORECASE)),
    ("2. Tabla comparativa", re.compile(r"###\s*2\.\s*Tabla\s+comparativa\b", re.IGNORECASE)),
    ("3. Ajustes SEO en Elementor", re.compile(r"###\s*3\.\s*Ajustes\b", re.IGNORECASE)),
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


def build_audit_prompt(guia_tono: str, page: dict[str, Any]) -> str:
    """Genera el prompt estricto de auditoría editorial con 3 secciones."""
    titulo = page.get("titulo", "")
    page_id = page.get("id", "")
    url = page.get("url", "")
    ultima_mod = page.get("ultima_modificacion", "")
    contenido_texto = format_page_blocks(page.get("bloques", []))

    return f"""Eres un auditor editorial y especialista en SEO para WordPress y Elementor.
Tu tarea es auditar el contenido de la siguiente página siguiendo estrictamente la Guía de Tono y Estilo proporcionada.

=== GUÍA DE TONO Y ESTILO ===
{guia_tono}

=== PÁGINA A AUDITAR ===
Título: {titulo}
ID: {page_id}
URL: {url}
Última modificación: {ultima_mod}

Contenido extraído:
{contenido_texto}

=== REGLAS DE AUDITORÍA ===
- No inventes datos institucionales, cifras, nombres propios ni testimonios reales.
- No modifiques términos protegidos definidos en la Guía de Tono, referentes técnicos o institucionales, normas legales ni fechas históricas sin marcarlos explícitamente como [Revisión manual].
- Detecta y señala errores ortográficos, palabras incompletas, texto repetido o placeholder, cambios bruscos de registro o mezclas de tratamiento (tú/usted/vos) y discordancias gramaticales.
- Verifica que el uso de los términos propios, gentilicios, lemas o eslóganes definidos en la Guía de Tono sea consistente cuando aplique.
- Evalúa la jerarquía HTML actual (debe existir un único H1 por página, H2 para secciones principales, H3 para tarjetas o subtítulos y P para párrafos).

=== FORMATO OBLIGATORIO DE SALIDA (en Markdown) ===
## Reporte de Auditoría: {titulo} (ID: {page_id})

### 1. Diagnóstico general
- Alineación con la voz de marca.
- Errores críticos encontrados (ortografía, texto placeholder/repetido, datos desactualizados, mezclas de tú/usted).

### 2. Tabla comparativa de mejoras editoriales
Tabla Markdown con exactamente las columnas:
| Sección / Bloque | Texto original | Propuesta mejorada | Motivo del cambio |
(Incluye únicamente los bloques que requieran corrección o mejora real; no modifiques datos legales o fechas históricas sin marcarlos como [Revisión manual].)

### 3. Ajustes de estructura y jerarquía en Elementor (SEO)
Lista concreta de ajustes de etiquetas HTML (H1, H2, H3, P) para mejorar la jerarquía, semántica y legibilidad.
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


def call_gemini_api(
    prompt: str,
    api_key: str,
    model: str = DEFAULT_MODEL,
    timeout: int = DEFAULT_TIMEOUT,
    provider_mode: str = "auto",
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
            if exc.code in (401, 403) and idx < len(providers) - 1:
                continue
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


def validate_report_markdown(text: str) -> list[str]:
    """Valida estructura mínima de 3 secciones y ausencia de caracteres rotos."""
    issues: list[str] = []
    if not text.strip():
        issues.append("El reporte está vacío.")
        return issues
    if "\ufffd" in text:
        issues.append("Contiene carácter de reemplazo Unicode (\\ufffd).")
    for label, pattern in SECTION_PATTERNS:
        if not pattern.search(text):
            issues.append(f"Falta la sección obligatoria: {label}.")
    return issues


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
) -> int:
    """Ejecuta la selección y auditoría editorial según el modo solicitado."""
    pages = load_pages(pages_file, sync=sync, config_path=config_file)
    state = load_monitoring_state(state_file)
    selected = select_pages(pages, state, ids=ids, incremental=incremental)

    if not selected:
        print("No hay páginas pendientes para auditar.")
        return 0

    print(f"Páginas seleccionadas: {len(selected)} (total en inventario: {len(pages)})")
    for page, reason in selected:
        print(
            f"  - [{page['id']}] {page['titulo']} | motivo={reason} | "
            f"ultima_modificacion={page.get('ultima_modificacion')}"
        )

    if dry_run:
        print("Modo --dry-run activo: no se llamó a la API ni se modificaron archivos.")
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
            prompt = build_audit_prompt(guia_tono, page)
            report_text, used_provider = call_gemini_api(
                prompt=prompt,
                api_key=api_key,
                model=model,
                provider_mode=provider_mode,
            )
            issues = validate_report_markdown(report_text)
            output_path = save_report(output_dir, page, report_text)

            if issues:
                failures += 1
                print(
                    f"  ADVERTENCIA -> Reporte guardado en {output_path}, "
                    f"pero falló la validación: {'; '.join(issues)}"
                )
            else:
                now_iso = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
                state["ultima_ejecucion"] = now_iso
                state.setdefault("paginas", {})[page_id] = {
                    "id": page["id"],
                    "titulo": titulo,
                    "url": page.get("url", ""),
                    "ultima_modificacion": page.get("ultima_modificacion"),
                    "ultima_auditoria": now_iso,
                    "archivo_reporte": format_relative_path(output_path, base_dir=base_dir),
                    "modelo": model,
                }
                save_monitoring_state(state_file, state)
                updated_count += 1
                print(f"  OK ({used_provider}) -> Guardado en {output_path}")
        except Exception as exc:  # noqa: BLE001 - reporta error limpio sin exponer clave
            failures += 1
            print(f"  ERROR al auditar [{page_id}] {titulo}: {exc}")

        if idx < len(selected) - 1 and delay > 0:
            time.sleep(delay)

    print(
        f"\nProceso finalizado. Exitosas: {updated_count} | "
        f"Con error/advertencia: {failures}."
    )
    return 1 if failures else 0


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
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directorio donde se guardan los reportes Markdown.",
    )
    return parser.parse_args(argv)


def resolve_audit_paths(
    args: argparse.Namespace,
) -> tuple[Path, Path, Path, Path, Path, Path]:
    """Resuelve rutas de trabajo según --site o la raíz del proyecto."""
    base_dir = resolve_site_dir(args.site)
    pages_file = args.pages_file if args.pages_file is not None else base_dir / "paginas_limpias.json"
    tone_file = args.tone_file if args.tone_file is not None else base_dir / "guia_tono.md"
    state_file = args.state_file if args.state_file is not None else base_dir / "estado_monitoreo.json"
    config_file = args.config_file if args.config_file is not None else base_dir / "config.json"
    output_dir = args.output_dir if args.output_dir is not None else base_dir / "reportes"
    return base_dir, pages_file, tone_file, state_file, config_file, output_dir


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

        base_dir, pages_file, tone_file, state_file, config_file, output_dir = (
            resolve_audit_paths(args)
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
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR fatal: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
