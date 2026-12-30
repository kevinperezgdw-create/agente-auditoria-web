"""Generador de Mapa de URLs interconectadas (100 % Python estándar, 0 consumo de Gemini).

Analiza únicamente enlaces contextuales dentro del contenido de cada página
extraída en paginas_limpias.json (excluyendo menús globales Header/Footer).
"""

from __future__ import annotations

import json
import re
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

TRACKING_PARAMS = {"fbclid", "gclid", "mc_cid", "mc_eid"}


def normalize_url(raw_url: str) -> str:
    """Normaliza URLs para comparación consistente sin #fragmentos ni barras finales."""
    cleaned = (raw_url or "").strip()
    if not cleaned:
        return ""
    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return ""

    host = (parsed.hostname or "").lower()
    if not host:
        return ""
    if host.startswith("www."):
        host = host[4:]

    port = parsed.port
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    netloc = host if (port is None or default_port) else f"{host}:{port}"

    path = re.sub(r"/{2,}", "/", parsed.path or "")
    if path != "/":
        path = path.rstrip("/")
    else:
        path = ""

    query_pairs = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in TRACKING_PARAMS
    ]
    query_pairs.sort()
    query = urllib.parse.urlencode(query_pairs)

    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


def _escape_md_cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def analyze_url_map(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """Construye el grafo de enlaces contextuales internos y externos."""
    has_links_field = any("enlaces" in p for p in pages)

    page_by_id: dict[Any, dict[str, Any]] = {}
    url_to_id: dict[str, Any] = {}
    for page in pages:
        pid = page.get("id")
        page_by_id[pid] = page
        norm_url = normalize_url(str(page.get("url", "")))
        if norm_url:
            url_to_id[norm_url] = pid

    incoming: dict[Any, set[Any]] = {pid: set() for pid in page_by_id}
    outgoing: dict[Any, set[Any]] = {pid: set() for pid in page_by_id}
    unmapped_internal: dict[Any, set[str]] = {pid: set() for pid in page_by_id}
    external: dict[Any, set[str]] = {pid: set() for pid in page_by_id}

    total_internal_edges = 0
    total_unmapped_links = 0
    total_external_links = 0
    all_unmapped_targets: dict[str, set[Any]] = {}

    for page in pages:
        src_id = page.get("id")
        enlaces = page.get("enlaces")
        if not isinstance(enlaces, list):
            continue

        for link in enlaces:
            if not isinstance(link, dict):
                continue
            href = str(link.get("href", "")).strip()
            tipo = str(link.get("tipo", "")).strip().lower()
            norm_href = normalize_url(href)
            if not norm_href:
                continue

            if tipo == "interno" or norm_href in url_to_id:
                target_id = url_to_id.get(norm_href)
                if target_id is not None:
                    if target_id != src_id and target_id not in outgoing[src_id]:
                        outgoing[src_id].add(target_id)
                        incoming[target_id].add(src_id)
                        total_internal_edges += 1
                else:
                    if norm_href not in unmapped_internal[src_id]:
                        unmapped_internal[src_id].add(norm_href)
                        total_unmapped_links += 1
                        all_unmapped_targets.setdefault(norm_href, set()).add(src_id)
            else:
                if norm_href not in external[src_id]:
                    external[src_id].add(norm_href)
                    total_external_links += 1

    ordered_ids = sorted(
        page_by_id.keys(),
        key=lambda pid: (
            str(page_by_id[pid].get("titulo", "")).lower(),
            str(pid),
        ),
    )

    inventory: list[dict[str, Any]] = []
    huerfanas: list[dict[str, Any]] = []
    callejones: list[dict[str, Any]] = []

    for pid in ordered_ids:
        page = page_by_id[pid]
        in_ids = sorted(incoming[pid], key=lambda x: str(x))
        out_ids = sorted(outgoing[pid], key=lambda x: str(x))
        unmapped_list = sorted(unmapped_internal[pid])
        ext_list = sorted(external[pid])

        es_huerfana = len(in_ids) == 0
        es_callejon = len(out_ids) == 0

        estados: list[str] = []
        if es_huerfana:
            estados.append("Huérfana")
        if es_callejon:
            estados.append("Callejón sin salida")
        estado_txt = ", ".join(estados) if estados else "Conectada"

        record = {
            "id": pid,
            "titulo": str(page.get("titulo", "")).strip() or f"ID {pid}",
            "url": str(page.get("url", "")).strip(),
            "entrantes_ids": in_ids,
            "salientes_ids": out_ids,
            "entrantes": len(in_ids),
            "salientes": len(out_ids),
            "otros_internos": len(unmapped_list),
            "externos": len(ext_list),
            "otros_internos_urls": unmapped_list,
            "externos_urls": ext_list,
            "estado": estado_txt,
        }
        inventory.append(record)
        if es_huerfana:
            huerfanas.append(record)
        if es_callejon:
            callejones.append(record)

    return {
        "has_links_field": has_links_field,
        "total_paginas": len(pages),
        "total_conexiones_internas": total_internal_edges,
        "total_otros_internos": total_unmapped_links,
        "total_enlaces_externos": total_external_links,
        "inventory": inventory,
        "huerfanas": huerfanas,
        "callejones_sin_salida": callejones,
        "otros_internos_detalle": [
            {"url": url, "origenes_ids": sorted(srcs, key=lambda x: str(x))}
            for url, srcs in sorted(all_unmapped_targets.items())
        ],
        "page_titles": {
            pid: (str(page_by_id[pid].get("titulo", "")).strip() or f"ID {pid}")
            for pid in page_by_id
        },
    }


def render_url_map_markdown(analysis: dict[str, Any], site_label: str) -> str:
    """Renderiza mapa_urls.md usando únicamente tablas y listas estructuradas."""
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    lines: list[str] = [
        f"# Mapa de URLs Interconectadas — {site_label}",
        "",
        f"> Generado automáticamente el {today} (100 % Python estándar, 0 consumo de Gemini).",
        "> **Nota de alcance:** Este análisis evalúa únicamente **enlaces contextuales dentro del contenido** de cada página (`/wp-json/wp/v2/pages`), excluyendo los menús globales de cabecera (*Header*) y pie de página (*Footer*).",
        "",
    ]

    if not analysis["has_links_field"]:
        lines.extend(
            [
                "> **Aviso:** El archivo `paginas_limpias.json` actual no contiene la lista `enlaces`. "
                "Ejecuta `python agente_auditor.py --sync --url-map` (o `python wp_extractor.py`) "
                "para extraer los enlaces reales del sitio.",
                "",
            ]
        )

    lines.extend(
        [
            "## 1. Resumen cuantitativo",
            "",
            "| Métrica | Valor |",
            "| :--- | :---: |",
            f"| Total de páginas analizadas | {analysis['total_paginas']} |",
            f"| Conexiones internas entre páginas (contextuales) | {analysis['total_conexiones_internas']} |",
            f"| Otros enlaces internos (entradas, PDF, archivos) | {analysis['total_otros_internos']} |",
            f"| Enlaces externos únicos por página | {analysis['total_enlaces_externos']} |",
            f"| Páginas huérfanas (0 entrantes contextuales) | {len(analysis['huerfanas'])} |",
            f"| Callejones sin salida (0 salientes contextuales) | {len(analysis['callejones_sin_salida'])} |",
            "",
            "## 2. Inventario de enlaces por página",
            "",
            "| ID | Página | Entrantes internos | Salientes internos | Otros internos | Externos | Estado |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
        ]
    )

    for rec in analysis["inventory"]:
        lines.append(
            f"| {rec['id']} | {_escape_md_cell(rec['titulo'])} | "
            f"{rec['entrantes']} | {rec['salientes']} | "
            f"{rec['otros_internos']} | {rec['externos']} | {rec['estado']} |"
        )

    lines.extend(
        [
            "",
            "## 3. Páginas huérfanas y callejones sin salida",
            "",
            "> Recuerda que una página puede aparecer aquí aunque esté enlazada en el menú principal o footer, "
            "ya que se miden solo **enlaces contextuales del contenido**.",
            "",
            f"### Páginas huérfanas ({len(analysis['huerfanas'])})",
        ]
    )
    if analysis["huerfanas"]:
        for rec in analysis["huerfanas"]:
            url_part = f" — `{rec['url']}`" if rec["url"] else ""
            lines.append(f"- **{rec['titulo']}** (ID `{rec['id']}`){url_part}")
    else:
        lines.append("- Ninguna página huérfana detectada en el contenido.")

    lines.extend(
        [
            "",
            f"### Callejones sin salida ({len(analysis['callejones_sin_salida'])})",
        ]
    )
    if analysis["callejones_sin_salida"]:
        for rec in analysis["callejones_sin_salida"]:
            url_part = f" — `{rec['url']}`" if rec["url"] else ""
            lines.append(f"- **{rec['titulo']}** (ID `{rec['id']}`){url_part}")
    else:
        lines.append("- Ningún callejón sin salida detectado en el contenido.")

    lines.extend(
        [
            "",
            "## 4. Grafo de conexiones (Origen → Destinos)",
            "",
        ]
    )
    titles = analysis["page_titles"]
    has_edges = False
    for rec in analysis["inventory"]:
        if rec["salientes_ids"]:
            has_edges = True
            destinos = ", ".join(
                f"{titles.get(dst, dst)} (`{dst}`)" for dst in rec["salientes_ids"]
            )
            lines.append(f"- **{rec['titulo']}** (`{rec['id']}`) → {destinos}")
    if not has_edges:
        lines.append("- No se registraron conexiones internas contextuales entre páginas.")

    otros = analysis["otros_internos_detalle"]
    if otros:
        lines.extend(
            [
                "",
                "### Otros enlaces internos (no corresponden a páginas del inventario)",
                "",
            ]
        )
        for item in otros[:100]:
            origins = ", ".join(f"`{oid}`" for oid in item["origenes_ids"])
            lines.append(f"- `{item['url']}` (desde ID: {origins})")
        if len(otros) > 100:
            lines.append(f"- *... y {len(otros) - 100} enlace(s) interno(s) adicional(es).*")

    return "\n".join(lines).rstrip() + "\n"


def generate_url_map(
    pages_file: Path,
    output_file: Path,
    site_name: str | None = None,
    dry_run: bool = False,
) -> int:
    """Lee paginas_limpias.json y genera mapa_urls.md en UTF-8 sin BOM."""
    if not pages_file.is_file():
        raise FileNotFoundError(f"No se encontró el archivo de páginas: {pages_file}")

    pages = json.loads(pages_file.read_text(encoding="utf-8-sig"))
    if not isinstance(pages, list):
        raise ValueError(f"Se esperaba una lista de páginas en {pages_file}.")

    analysis = analyze_url_map(pages)
    if dry_run:
        print(
            f"Mapa de URLs (--dry-run): {analysis['total_paginas']} página(s), "
            f"{analysis['total_conexiones_internas']} conexión(es) interna(s), "
            f"{len(analysis['huerfanas'])} huérfana(s), "
            f"{len(analysis['callejones_sin_salida'])} callejón(es) sin salida -> "
            f"{output_file}. No se escribieron archivos."
        )
        return 0

    site_label = site_name.strip() if site_name and site_name.strip() else Path.cwd().name
    markdown = render_url_map_markdown(analysis, site_label)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(markdown, encoding="utf-8", newline="\n")
    print(f"OK -> Mapa de URLs guardado en {output_file}")
    return 0
