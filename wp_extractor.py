"""Extractor y limpiador de solo lectura (GET) para la REST API de WordPress + Elementor.

Utiliza únicamente la librería estándar de Python para facilitar la replicación
en otros sitios WordPress y el despliegue en Google Cloud.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

HEADING_AND_TEXT_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "li"}
SKIP_TAGS = {"script", "style", "noscript", "svg"}
DEFAULT_TIMEOUT = 60
DEFAULT_PER_PAGE = 100
USER_AGENT = "AgenteAuditoriaWeb/1.0"
SITES_DIR_NAME = "sitios"
SITE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")


def validate_site_name(site: str) -> str:
    """Valida que el nombre del sitio sea seguro y no permita path traversal."""
    cleaned = str(site or "").strip()
    if not SITE_NAME_RE.fullmatch(cleaned):
        raise ValueError(
            "Nombre de sitio inválido. Usa solo letras, números, guiones o guiones bajos "
            "(1-64 caracteres, empezando por letra o número)."
        )
    return cleaned


def resolve_site_dir(site: str | None, root_dir: Path | None = None) -> Path:
    """Resuelve el directorio base para un sitio (sitios/<nombre>/) o la raíz."""
    base = root_dir if root_dir is not None else Path(".")
    if site is None or not str(site).strip():
        return base
    return base / SITES_DIR_NAME / validate_site_name(site)


# ---------------------------------------------------------------------------
# Configuración y seguridad
# ---------------------------------------------------------------------------

def load_wp_config(config_path: Path) -> dict[str, str]:
    """Carga wp_url, wp_user y wp_app_password desde entorno o config.json."""
    file_cfg: dict[str, Any] = {}
    if config_path.exists():
        loaded = json.loads(config_path.read_text(encoding="utf-8-sig"))
        if isinstance(loaded, dict):
            file_cfg = loaded

    wp_url = (
        os.environ.get("WP_URL", "").strip()
        or str(file_cfg.get("wp_url", "")).strip()
    )
    wp_user = (
        os.environ.get("WP_USER", "").strip()
        or str(file_cfg.get("wp_user", "")).strip()
    )
    wp_app_password = (
        os.environ.get("WP_APP_PASSWORD", "").strip()
        or str(file_cfg.get("wp_app_password", "")).strip()
    )

    if not wp_url:
        raise ValueError(
            f"No se encontró 'WP_URL' en el entorno ni 'wp_url' en {config_path}."
        )
    if not wp_url.startswith(("http://", "https://")):
        raise ValueError(
            "El valor de 'wp_url' debe comenzar con http:// o https://."
        )

    return {
        "wp_url": wp_url.rstrip("/"),
        "wp_user": wp_user,
        "wp_app_password": wp_app_password,
    }


def _build_wp_headers(wp_user: str, wp_app_password: str) -> tuple[dict[str, str], list[str]]:
    """Construye cabeceras de solo lectura con Basic Auth opcional."""
    headers = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    }
    secrets: list[str] = []
    if wp_user and wp_app_password:
        raw_credentials = f"{wp_user}:{wp_app_password}".encode("utf-8")
        token = base64.b64encode(raw_credentials).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
        secrets.extend([wp_app_password, token])
    return headers, secrets


def _sanitize_wp_error(text: str, secrets: list[str]) -> str:
    """Elimina cualquier secreto posible, compacta espacios y recorta el mensaje."""
    cleaned = text
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[REDACTADO]")
    cleaned = " ".join(cleaned.split())
    return cleaned[:400]


# ---------------------------------------------------------------------------
# Cliente REST API WordPress (estrictamente GET)
# ---------------------------------------------------------------------------

def fetch_wp_pages(
    wp_url: str,
    wp_user: str = "",
    wp_app_password: str = "",
    per_page: int = DEFAULT_PER_PAGE,
    timeout: int = DEFAULT_TIMEOUT,
) -> list[dict[str, Any]]:
    """Descarga todas las páginas publicadas mediante peticiones GET."""
    base_url = wp_url.rstrip("/")
    headers, secrets = _build_wp_headers(wp_user, wp_app_password)

    all_pages: list[dict[str, Any]] = []
    page_num = 1
    total_pages = 1

    while page_num <= total_pages:
        query = urllib.parse.urlencode(
            {
                "per_page": per_page,
                "status": "publish",
                "page": page_num,
            }
        )
        endpoint = f"{base_url}/wp-json/wp/v2/pages?{query}"
        request = urllib.request.Request(
            url=endpoint,
            headers=headers,
            method="GET",
        )

        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw_body = response.read().decode("utf-8")
                header_total = response.headers.get("X-WP-TotalPages")
                if page_num == 1 and header_total:
                    try:
                        total_pages = max(1, int(header_total))
                    except ValueError:
                        total_pages = 1
        except urllib.error.HTTPError as exc:
            detail = _sanitize_wp_error(
                exc.read().decode("utf-8", errors="replace"),
                secrets,
            )
            raise RuntimeError(
                f"Error HTTP {exc.code} al consultar WordPress (GET página {page_num}): {detail}"
            ) from None
        except urllib.error.URLError as exc:
            reason = _sanitize_wp_error(str(exc.reason), secrets)
            raise RuntimeError(
                f"Error de red al consultar WordPress (GET página {page_num}): {reason}"
            ) from None

        batch = json.loads(raw_body)
        if not isinstance(batch, list):
            raise RuntimeError(
                f"Respuesta inesperada de WordPress en página {page_num}: se esperaba una lista."
            )

        all_pages.extend(batch)
        page_num += 1

    return all_pages


# ---------------------------------------------------------------------------
# Parser y limpieza HTML para Elementor
# ---------------------------------------------------------------------------

def clean_text(raw_text: str) -> str:
    """Decodifica entidades HTML y normaliza espacios en blanco."""
    return " ".join(html.unescape(raw_text).split())


def _normalize_host(url: str) -> str:
    """Devuelve el dominio en minúsculas sin prefijo www."""
    if not url:
        return ""
    host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _resolve_href(raw_href: str, page_url: str) -> str | None:
    """Resuelve enlaces http/https válidos e ignora anclas, mailto, tel o javascript."""
    href = (raw_href or "").strip()
    if not href or href.startswith("#"):
        return None
    lower = href.lower()
    if lower.startswith(("javascript:", "mailto:", "tel:", "data:")):
        return None
    resolved = urllib.parse.urljoin(page_url, href) if page_url else href
    parsed = urllib.parse.urlsplit(resolved)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    return resolved


class ElementorHTMLParser(HTMLParser):
    """Extrae bloques editoriales (h1-h6, p, li, boton_cta), enlaces e imágenes."""

    def __init__(self, page_url: str = "", site_host: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.page_url = (page_url or "").strip()
        self.site_host = (site_host or _normalize_host(self.page_url)).strip().lower()
        self.blocks: list[dict[str, str]] = []
        self.links: list[dict[str, str]] = []
        self.images: list[dict[str, str]] = []
        self.stack: list[tuple[str, str, list[str]]] = []
        self._link_stack: list[dict[str, Any]] = []
        self._seen_links: set[tuple[str, str, str]] = set()
        self._seen_images: set[tuple[str, str]] = set()
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in SKIP_TAGS:
            self.skip_depth += 1
            return
        if self.skip_depth > 0:
            return
        if t == "br":
            if self.stack:
                self.stack[-1][2].append(" ")
            if self._link_stack:
                self._link_stack[-1]["buffer"].append(" ")
            return

        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = attr_map.get("class", "").split()

        if t in HEADING_AND_TEXT_TAGS:
            self.stack.append((t, t, []))
        elif t == "a" and "elementor-button" in classes:
            self.stack.append(("a", "boton_cta", []))

        if t == "a":
            resolved = _resolve_href(attr_map.get("href", ""), self.page_url)
            if resolved:
                link_host = _normalize_host(resolved)
                tipo = (
                    "interno"
                    if self.site_host and link_host == self.site_host
                    else "externo"
                )
                fallback_text = clean_text(
                    attr_map.get("aria-label", "") or attr_map.get("title", "")
                )
                self._link_stack.append(
                    {
                        "href": resolved,
                        "tipo": tipo,
                        "buffer": [],
                        "fallback": fallback_text,
                    }
                )
            else:
                self._link_stack.append({"href": None, "buffer": [], "fallback": ""})

        elif t == "img":
            alt = clean_text(attr_map.get("alt", ""))
            if alt and self._link_stack and not self._link_stack[-1]["fallback"]:
                self._link_stack[-1]["fallback"] = alt

            raw_src = attr_map.get("src", "").strip()
            if not raw_src or raw_src.lower().startswith("data:image/"):
                raw_src = (
                    attr_map.get("data-src", "").strip()
                    or attr_map.get("data-lazy-src", "").strip()
                    or attr_map.get("data-orig-file", "").strip()
                )
            if raw_src and not raw_src.lower().startswith("data:"):
                resolved_src = (
                    urllib.parse.urljoin(self.page_url, raw_src)
                    if self.page_url
                    else raw_src
                )
                key = (resolved_src, alt)
                if key not in self._seen_images:
                    self._seen_images.add(key)
                    self.images.append({"src": resolved_src, "alt": alt})

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in SKIP_TAGS:
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth > 0:
            return

        if t == "a" and self._link_stack:
            link_entry = self._link_stack.pop()
            if link_entry.get("href"):
                text = clean_text("".join(link_entry["buffer"])) or link_entry["fallback"]
                key = (link_entry["href"], text, link_entry["tipo"])
                if key not in self._seen_links:
                    self._seen_links.add(key)
                    self.links.append(
                        {
                            "href": link_entry["href"],
                            "texto": text,
                            "tipo": link_entry["tipo"],
                        }
                    )

        for idx in range(len(self.stack) - 1, -1, -1):
            if self.stack[idx][0] == t:
                _, tipo, buffer = self.stack.pop(idx)
                text = clean_text("".join(buffer))
                if text:
                    self.blocks.append({"tipo": tipo, "texto": text})
                break

    def handle_data(self, data: str) -> None:
        if self.skip_depth == 0:
            if self.stack:
                self.stack[-1][2].append(data)
            if self._link_stack:
                self._link_stack[-1]["buffer"].append(data)


def extract_page_elements(
    rendered_html: str,
    page_url: str = "",
    site_host: str = "",
) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
    """Extrae (bloques, enlaces, imagenes) desde HTML renderizado de WordPress/Elementor."""
    parser = ElementorHTMLParser(page_url=page_url, site_host=site_host)
    parser.feed(rendered_html or "")
    parser.close()
    return parser.blocks, parser.links, parser.images


def extract_blocks(rendered_html: str) -> list[dict[str, str]]:
    """Extrae bloques limpios desde el HTML renderizado de WordPress/Elementor."""
    bloques, _, _ = extract_page_elements(rendered_html)
    return bloques


def clean_wp_pages(
    raw_pages: list[dict[str, Any]],
    site_url: str = "",
) -> list[dict[str, Any]]:
    """Transforma la respuesta cruda de WordPress al esquema de paginas_limpias.json."""
    site_host = _normalize_host(site_url)
    if not site_host:
        for raw_page in raw_pages:
            if isinstance(raw_page, dict) and raw_page.get("link"):
                site_host = _normalize_host(str(raw_page.get("link", "")))
                if site_host:
                    break

    cleaned: list[dict[str, Any]] = []
    for raw_page in raw_pages:
        if not isinstance(raw_page, dict):
            continue
        title_obj = raw_page.get("title") or {}
        content_obj = raw_page.get("content") or {}
        titulo = clean_text(str(title_obj.get("rendered", "")))
        page_url = str(raw_page.get("link", "")).strip()
        rendered_html = str(content_obj.get("rendered", ""))
        bloques, enlaces, imagenes = extract_page_elements(
            rendered_html,
            page_url=page_url,
            site_host=site_host,
        )
        cleaned.append(
            {
                "id": raw_page.get("id"),
                "titulo": titulo,
                "url": page_url,
                "ultima_modificacion": raw_page.get("modified"),
                "total_bloques": len(bloques),
                "bloques": bloques,
                "enlaces": enlaces,
                "imagenes": imagenes,
            }
        )
    return cleaned


def save_clean_pages(pages: list[dict[str, Any]], output_path: Path) -> None:
    """Respalda la versión previa en *_prev.json y guarda paginas_limpias.json en UTF-8 sin BOM."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.is_file():
        prev_path = output_path.with_name(f"{output_path.stem}_prev{output_path.suffix}")
        shutil.copy2(output_path, prev_path)
    output_path.write_text(
        json.dumps(pages, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def sync_wp_pages(
    config_path: Path | None = None,
    output_path: Path | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    site: str | None = None,
) -> list[dict[str, Any]]:
    """Sincroniza y limpia las páginas publicadas desde WordPress (solo lectura GET)."""
    site_dir = resolve_site_dir(site)
    resolved_config = config_path if config_path is not None else site_dir / "config.json"
    resolved_output = output_path if output_path is not None else site_dir / "paginas_limpias.json"

    cfg = load_wp_config(resolved_config)
    raw_pages = fetch_wp_pages(
        wp_url=cfg["wp_url"],
        wp_user=cfg["wp_user"],
        wp_app_password=cfg["wp_app_password"],
        timeout=timeout,
    )
    cleaned_pages = clean_wp_pages(raw_pages, site_url=cfg["wp_url"])
    save_clean_pages(cleaned_pages, resolved_output)
    print(
        f"Sincronización WordPress (GET) completada desde {cfg['wp_url']}: "
        f"{len(cleaned_pages)} páginas guardadas en {resolved_output}"
    )
    return cleaned_pages


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extractor de solo lectura (GET) para WordPress + Elementor."
    )
    parser.add_argument(
        "--site",
        default=None,
        help="Nombre del sitio dentro de sitios/<nombre>/ (si se omite, usa la raíz).",
    )
    parser.add_argument(
        "--config-file",
        type=Path,
        default=None,
        help="Ruta personalizada de config.json (prioriza variables de entorno WP_*).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Ruta de salida para paginas_limpias.json.",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"Tiempo límite HTTP en segundos (por defecto: {DEFAULT_TIMEOUT}).",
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
    try:
        sync_wp_pages(
            config_path=args.config_file,
            output_path=args.output,
            timeout=args.timeout,
            site=args.site,
        )
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR fatal: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
