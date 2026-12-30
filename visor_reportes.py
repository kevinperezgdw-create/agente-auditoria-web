"""Visor web local de solo lectura para reportes editoriales de Agente de Auditoría Web.

Utiliza únicamente la librería estándar de Python y sirve una interfaz offline
enlazada estrictamente a 127.0.0.1 con lista blanca de archivos.
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import sys
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765

MASTER_DOCS = (
    {
        "id": "resumen",
        "titulo": "Resumen ejecutivo",
        "descripcion": "Plan de acción priorizado del sitio",
        "ruta": "resumen_ejecutivo_sitio.md",
    },
    {
        "id": "mapa_urls",
        "titulo": "Mapa de URLs",
        "descripcion": "Enlaces internos, huérfanas y grafo",
        "ruta": "mapa_urls.md",
    },
    {
        "id": "seguridad",
        "titulo": "Seguridad y anomalías",
        "descripcion": "Enlaces rotos, cambios y consistencia",
        "ruta": "reporte_seguridad.md",
    },
    {
        "id": "guia_tono",
        "titulo": "Guía de tono",
        "descripcion": "Referencia única de voz institucional",
        "ruta": "guia_tono.md",
    },
    {
        "id": "readme",
        "titulo": "README",
        "descripcion": "Arquitectura, replicación y nube",
        "ruta": "README.md",
    },
)

SITES_DIR_NAME = "sitios"
SITE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
SHARED_ROOT_DOCS = {"README.md"}
ALLOWED_ROOT_FILES = {doc["ruta"] for doc in MASTER_DOCS} | {"estado_monitoreo.json"}
REPORT_FILENAME_RE = re.compile(r"^(\d+)_(.+)$")
MANUAL_REVIEW_RE = re.compile(r"revisi[oó]n\s+manual", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Seguridad y lista blanca estricta (soporte multi-sitio)
# ---------------------------------------------------------------------------

def validate_site_id(raw_site: str | None) -> str | None:
    """Valida el identificador de sitio. None o vacío representa la raíz."""
    if raw_site is None:
        return None
    decoded = urllib.parse.unquote(str(raw_site)).strip()
    if not decoded or decoded == "__root__":
        return None
    if not SITE_NAME_RE.fullmatch(decoded):
        raise PermissionError("Sitio no permitido.")
    return decoded


def resolve_site_root(root_dir: Path, raw_site: str | None) -> tuple[Path, str | None]:
    """Resuelve de forma segura la carpeta del sitio y bloquea escapes de ruta."""
    root_resolved = root_dir.resolve()
    site_id = validate_site_id(raw_site)
    if site_id is None:
        return root_resolved, None

    sites_parent = (root_resolved / SITES_DIR_NAME).resolve()
    if sites_parent.parent != root_resolved or not sites_parent.is_dir():
        raise FileNotFoundError("Sitio no encontrado.")

    candidate = (sites_parent / site_id).resolve()
    if candidate.parent != sites_parent:
        raise PermissionError("Sitio no permitido.")
    if not candidate.is_dir():
        raise FileNotFoundError("Sitio no encontrado.")
    return candidate, site_id


def _count_reports(site_root: Path) -> int:
    reportes_dir = site_root / "reportes"
    if not reportes_dir.is_dir():
        return 0
    return sum(1 for _ in reportes_dir.glob("*.md"))


def _has_root_site_data(root_dir: Path) -> bool:
    if (root_dir / "resumen_ejecutivo_sitio.md").is_file():
        return True
    if (root_dir / "estado_monitoreo.json").is_file():
        return True
    return _count_reports(root_dir) > 0


def discover_sites(root_dir: Path) -> dict[str, Any]:
    """Detecta los sitios disponibles en sitios/ y la raíz si corresponde."""
    root_resolved = root_dir.resolve()
    sitios_list: list[dict[str, Any]] = []

    sites_parent = root_resolved / SITES_DIR_NAME
    if sites_parent.is_dir():
        for entry in sorted(sites_parent.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_dir() or not SITE_NAME_RE.fullmatch(entry.name):
                continue
            resolved_entry = entry.resolve()
            if resolved_entry.parent != sites_parent.resolve():
                continue
            sitios_list.append(
                {
                    "id": entry.name,
                    "label": entry.name,
                    "ruta_base": f"{SITES_DIR_NAME}/{entry.name}",
                    "total_reportes": _count_reports(resolved_entry),
                }
            )

    if not sitios_list or _has_root_site_data(root_resolved):
        sitios_list.append(
            {
                "id": "",
                "label": "Raíz del proyecto",
                "ruta_base": ".",
                "total_reportes": _count_reports(root_resolved),
            }
        )

    return {
        "sitios": sitios_list,
        "sitio_por_defecto": sitios_list[0]["id"],
    }


def normalize_relative_path(raw_ruta: str) -> str:
    """Normaliza una ruta relativa y bloquea patrones peligrosos."""
    decoded = urllib.parse.unquote(raw_ruta).strip()
    if not decoded or "\x00" in decoded or ":" in decoded:
        raise PermissionError("Ruta no permitida.")

    normalized = decoded.replace("\\", "/").lstrip("/")
    if not normalized or normalized.startswith("."):
        raise PermissionError("Ruta no permitida.")

    parts = normalized.split("/")
    if any(part in ("", ".", "..") or part.startswith(".") for part in parts):
        raise PermissionError("Ruta no permitida.")

    return normalized


def resolve_allowed_file(
    root_dir: Path,
    raw_ruta: str,
    raw_site: str | None = None,
) -> tuple[Path, str]:
    """Valida que la ruta pertenezca a la lista blanca y devuelve (Path, ruta_normalizada)."""
    root_resolved = root_dir.resolve()
    site_root, _ = resolve_site_root(root_resolved, raw_site)
    normalized = normalize_relative_path(raw_ruta)

    if normalized in SHARED_ROOT_DOCS:
        candidate = (root_resolved / normalized).resolve()
        if candidate.parent != root_resolved:
            raise PermissionError("Acceso denegado.")
        if not candidate.is_file():
            raise FileNotFoundError("Documento no encontrado.")
        return candidate, normalized

    if normalized in ALLOWED_ROOT_FILES:
        candidate = (site_root / normalized).resolve()
        if candidate.parent != site_root:
            raise PermissionError("Acceso denegado.")
        if not candidate.is_file():
            raise FileNotFoundError("Documento no encontrado.")
        return candidate, normalized

    if normalized.startswith("reportes/"):
        rel_parts = normalized.split("/")
        if len(rel_parts) != 2 or not rel_parts[1].lower().endswith(".md"):
            raise PermissionError("Acceso denegado.")
        reportes_dir = (site_root / "reportes").resolve()
        if reportes_dir.parent != site_root:
            raise PermissionError("Acceso denegado.")
        candidate = (reportes_dir / rel_parts[1]).resolve()
        if candidate.parent != reportes_dir:
            raise PermissionError("Acceso denegado.")
        if not candidate.is_file():
            raise FileNotFoundError("Reporte no encontrado.")
        return candidate, normalized

    raise PermissionError("Acceso denegado.")


# ---------------------------------------------------------------------------
# Índice dinámico en memoria (cruzado con estado_monitoreo.json)
# ---------------------------------------------------------------------------

def _load_state(root_dir: Path) -> dict[str, Any]:
    state_path = root_dir / "estado_monitoreo.json"
    if not state_path.is_file():
        return {"ultima_ejecucion": None, "paginas": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict):
            data.setdefault("ultima_ejecucion", None)
            data.setdefault("paginas", {})
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"ultima_ejecucion": None, "paginas": {}}


def _index_state_maps(state: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_route: dict[str, dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for page_id, info in state.get("paginas", {}).items():
        if not isinstance(info, dict):
            continue
        by_id[str(page_id)] = info
        archivo = str(info.get("archivo_reporte", "")).replace("\\", "/").lstrip("/")
        if archivo:
            by_route[archivo] = info
    return by_route, by_id


def build_index(root_dir: Path, raw_site: str | None = None) -> dict[str, Any]:
    """Construye el índice dinámico de documentos maestros y reportes para un sitio."""
    root_resolved = root_dir.resolve()
    site_root, site_id = resolve_site_root(root_resolved, raw_site)
    state = _load_state(site_root)
    by_route, by_id = _index_state_maps(state)

    maestros: list[dict[str, Any]] = []
    for doc in MASTER_DOCS:
        base = root_resolved if doc["ruta"] in SHARED_ROOT_DOCS else site_root
        path = base / doc["ruta"]
        exists = path.is_file()
        maestros.append(
            {
                "id": doc["id"],
                "titulo": doc["titulo"],
                "descripcion": doc["descripcion"],
                "ruta": doc["ruta"],
                "categoria": "maestro",
                "existe": exists,
                "bytes": path.stat().st_size if exists else 0,
            }
        )

    reportes: list[dict[str, Any]] = []
    reportes_dir = site_root / "reportes"
    if reportes_dir.is_dir():
        for file_path in sorted(reportes_dir.glob("*.md")):
            rel_route = f"reportes/{file_path.name}"
            stem_match = REPORT_FILENAME_RE.match(file_path.stem)
            parsed_id = int(stem_match.group(1)) if stem_match else None
            parsed_title = stem_match.group(2).strip() if stem_match else file_path.stem

            meta = by_route.get(rel_route) or (by_id.get(str(parsed_id)) if parsed_id is not None else None) or {}
            try:
                content = file_path.read_text(encoding="utf-8-sig")
            except OSError:
                content = ""

            reportes.append(
                {
                    "id": meta.get("id", parsed_id),
                    "titulo": meta.get("titulo") or parsed_title,
                    "ruta": rel_route,
                    "categoria": "reporte",
                    "url": meta.get("url", ""),
                    "ultima_modificacion": meta.get("ultima_modificacion"),
                    "ultima_auditoria": meta.get("ultima_auditoria"),
                    "modelo": meta.get("modelo", ""),
                    "tiene_revision_manual": bool(MANUAL_REVIEW_RE.search(content)),
                    "bytes": file_path.stat().st_size,
                }
            )

    reportes.sort(key=lambda item: (item["id"] is None, -(item["id"] or 0), item["titulo"].lower()))

    return {
        "sitio": site_id or "",
        "ultima_ejecucion": state.get("ultima_ejecucion"),
        "total_maestros": sum(1 for item in maestros if item["existe"]),
        "total_reportes": len(reportes),
        "maestros": maestros,
        "reportes": reportes,
    }


def build_document_payload(
    root_dir: Path,
    raw_ruta: str,
    raw_site: str | None = None,
) -> dict[str, Any]:
    """Lee un documento permitido y adjunta metadatos cuando corresponde."""
    root_resolved = root_dir.resolve()
    site_root, site_id = resolve_site_root(root_resolved, raw_site)
    file_path, normalized = resolve_allowed_file(root_resolved, raw_ruta, raw_site=raw_site)
    content = file_path.read_text(encoding="utf-8-sig")

    master_match = next((doc for doc in MASTER_DOCS if doc["ruta"] == normalized), None)
    if master_match:
        return {
            "sitio": site_id or "",
            "ruta": normalized,
            "titulo": master_match["titulo"],
            "categoria": "maestro",
            "metadata": {
                "descripcion": master_match["descripcion"],
                "bytes": file_path.stat().st_size,
            },
            "contenido": content,
        }

    if normalized == "estado_monitoreo.json":
        return {
            "sitio": site_id or "",
            "ruta": normalized,
            "titulo": "Estado de monitoreo",
            "categoria": "estado",
            "metadata": {"bytes": file_path.stat().st_size},
            "contenido": content,
        }

    state = _load_state(site_root)
    by_route, by_id = _index_state_maps(state)
    stem_match = REPORT_FILENAME_RE.match(file_path.stem)
    parsed_id = int(stem_match.group(1)) if stem_match else None
    parsed_title = stem_match.group(2).strip() if stem_match else file_path.stem
    meta = by_route.get(normalized) or (by_id.get(str(parsed_id)) if parsed_id is not None else None) or {}

    return {
        "sitio": site_id or "",
        "ruta": normalized,
        "titulo": meta.get("titulo") or parsed_title,
        "categoria": "reporte",
        "metadata": {
            "id": meta.get("id", parsed_id),
            "url": meta.get("url", ""),
            "ultima_modificacion": meta.get("ultima_modificacion"),
            "ultima_auditoria": meta.get("ultima_auditoria"),
            "modelo": meta.get("modelo", ""),
            "tiene_revision_manual": bool(MANUAL_REVIEW_RE.search(content)),
            "bytes": file_path.stat().st_size,
        },
        "contenido": content,
    }


# ---------------------------------------------------------------------------
# Servidor HTTP local de solo lectura
# ---------------------------------------------------------------------------

class VisorRequestHandler(BaseHTTPRequestHandler):
    """Manejador HTTP de solo lectura con lista blanca estricta."""

    def __init__(self, *args: Any, root_dir: Path, **kwargs: Any) -> None:
        self.root_dir = root_dir
        super().__init__(*args, **kwargs)

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _reject_write(self) -> None:
        self._send_json(405, {"error": "Método no permitido (solo lectura GET)."})

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            html_path = self.root_dir / "visor" / "index.html"
            if not html_path.is_file():
                self._send_json(404, {"error": "No se encontró visor/index.html."})
                return
            html_bytes = html_path.read_text(encoding="utf-8-sig").encode("utf-8")
            self._send_bytes(200, "text/html; charset=utf-8", html_bytes)
            return

        if path == "/api/sitios":
            self._send_json(200, discover_sites(self.root_dir))
            return

        if path == "/api/indice":
            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            raw_site = (params.get("sitio") or [None])[0]
            try:
                self._send_json(200, build_index(self.root_dir, raw_site=raw_site))
            except PermissionError:
                self._send_json(403, {"error": "Sitio no permitido."})
            except FileNotFoundError:
                self._send_json(404, {"error": "Sitio no encontrado."})
            return

        if path == "/api/documento":
            params = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            raw_ruta = (params.get("ruta") or [""])[0]
            raw_site = (params.get("sitio") or [None])[0]
            if not raw_ruta:
                self._send_json(400, {"error": "Falta el parámetro 'ruta'."})
                return
            try:
                payload = build_document_payload(self.root_dir, raw_ruta, raw_site=raw_site)
            except PermissionError:
                self._send_json(403, {"error": "Acceso denegado."})
                return
            except FileNotFoundError:
                self._send_json(404, {"error": "Documento no encontrado."})
                return
            self._send_json(200, payload)
            return

        lower_path = urllib.parse.unquote(path).lower()
        if any(
            token in lower_path
            for token in ("config", ".env", "paginas_limpias", "..", "\\")
        ):
            self._send_json(403, {"error": "Acceso denegado."})
            return

        self._send_json(404, {"error": "Recurso no encontrado."})

    def do_POST(self) -> None:
        self._reject_write()

    def do_PUT(self) -> None:
        self._reject_write()

    def do_PATCH(self) -> None:
        self._reject_write()

    def do_DELETE(self) -> None:
        self._reject_write()

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        msg = format % args
        if any(k in msg.lower() for k in ("config", ".env")):
            msg = "[solicitud bloqueada por seguridad]"
        print(f"[visor] {self.address_string()} - {msg}")


def create_server(root_dir: Path, port: int, strict_port: bool = False) -> ThreadingHTTPServer:
    """Crea el servidor HTTP enlazado exclusivamente a 127.0.0.1."""
    handler = functools.partial(VisorRequestHandler, root_dir=root_dir)
    try:
        return ThreadingHTTPServer((DEFAULT_HOST, port), handler)
    except OSError:
        if strict_port:
            raise
        return ThreadingHTTPServer((DEFAULT_HOST, 0), handler)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Visor web local (solo lectura) para reportes editoriales de Agente de Auditoría Web."
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help=f"Puerto local en {DEFAULT_HOST} (por defecto: {DEFAULT_PORT}, busca puerto libre si está ocupado).",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Inicia el servidor sin abrir automáticamente el navegador.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Ruta raíz del proyecto agente-auditoria-web.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass

    args = parse_args(argv)
    strict_port = args.port is not None
    desired_port = args.port if args.port is not None else DEFAULT_PORT
    root_dir = args.root.resolve()

    if not (root_dir / "visor" / "index.html").is_file():
        print(f"ERROR: No se encontró visor/index.html en {root_dir}", file=sys.stderr)
        return 1

    try:
        server = create_server(root_dir=root_dir, port=desired_port, strict_port=strict_port)
    except OSError as exc:
        print(f"ERROR: No se pudo iniciar el servidor en {DEFAULT_HOST}:{desired_port} ({exc})", file=sys.stderr)
        return 1

    actual_port = server.server_address[1]
    url = f"http://{DEFAULT_HOST}:{actual_port}/"
    print(f"Visor editorial activo en: {url}")
    print("(Solo lectura local en 127.0.0.1. Presiona Ctrl+C para detener.)")

    if not args.no_browser:
        threading.Timer(0.4, webbrowser.open, args=[url]).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDeteniendo visor editorial...")
    finally:
        server.server_close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
