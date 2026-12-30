"""Módulo de Seguridad Editorial y Monitoreo de Anomalías (100 % librería estándar).

Incluye:
1. Verificador de enlaces rotos (HEAD con fallback GET ligero) y dominios externos inusuales.
2. Diff de cambios de texto entre paginas_limpias_prev.json y paginas_limpias.json.
3. Revisión de consistencia de datos clave (teléfonos, correos, direcciones, horarios y precios)
   reutilizando el cliente Gemini existente en agente_auditor.py.
"""

from __future__ import annotations

import concurrent.futures
import difflib
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

DEFAULT_LINK_TIMEOUT = 8
DEFAULT_MAX_WORKERS = 6
USER_AGENT = "AgenteAuditoriaWeb/1.0"
HEAD_FALLBACK_CODES = {400, 403, 405, 501}

SHORTENER_DOMAINS = {
    "bit.ly",
    "tinyurl.com",
    "t.co",
    "cutt.ly",
    "rb.gy",
    "is.gd",
    "ow.ly",
    "goo.gl",
    "shorturl.at",
}
SUSPICIOUS_KEYWORDS = (
    "casino",
    "bingo",
    "apuesta",
    "bet",
    "slot",
    "poker",
    "porn",
    "xxx",
    "viagra",
    "crypto-giveaway",
)
HIGH_RISK_TLDS = (".xyz", ".top", ".click", ".tk", ".ml", ".gq", ".cf")

EMAIL_RE = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
PHONE_RE = re.compile(r"(?:\+\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)[\s.-]?)?\d{3}[\s.-]?\d{3}[\s.-]?\d{4}\b|\bwhatsapp\b", re.IGNORECASE)
PRICE_RE = re.compile(r"\$\s?\d[\d.,]*(?:\s*(?:COP|USD|EUR|MXN))?|\b\d[\d.,]*\s*(?:COP|USD|EUR|MXN)\b", re.IGNORECASE)
SCHEDULE_RE = re.compile(
    r"\b(?:horario|lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo|\d{1,2}:\d{2}\s*(?:a\.?\s*m\.?|p\.?\s*m\.?)?)\b",
    re.IGNORECASE,
)
ADDRESS_RE = re.compile(
    r"\b(?:direcci[oó]n|calle|carrera|cra\.?|cll\.?|av\.?|avenida|diagonal|transversal|barrio|edificio|piso|oficina|sede)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# 1. Verificación de enlaces rotos y dominios externos inusuales
# ---------------------------------------------------------------------------

def collect_unique_links(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Agrupa todos los href http/https únicos junto con sus páginas de origen."""
    by_url: dict[str, dict[str, Any]] = {}
    for page in pages:
        pid = page.get("id")
        titulo = str(page.get("titulo", "")).strip() or f"ID {pid}"
        enlaces = page.get("enlaces")
        if not isinstance(enlaces, list):
            continue
        for link in enlaces:
            if not isinstance(link, dict):
                continue
            href = str(link.get("href", "")).strip()
            parsed = urllib.parse.urlsplit(href)
            if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
                continue
            clean_href = urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, parsed.query, "")
            )
            tipo = str(link.get("tipo", "externo")).strip().lower()
            entry = by_url.setdefault(
                clean_href,
                {"url": clean_href, "tipo": tipo, "origenes": {}},
            )
            entry["origenes"][pid] = titulo
    return sorted(by_url.values(), key=lambda x: x["url"])


def _do_http_probe(url: str, method: str, timeout: int) -> tuple[int, str]:
    headers = {"User-Agent": USER_AGENT}
    if method == "GET":
        headers["Range"] = "bytes=0-1023"
    req = urllib.request.Request(url=url, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if method == "GET":
            resp.read(1024)
        return int(getattr(resp, "status", 200)), method


def check_single_url(url: str, timeout: int = DEFAULT_LINK_TIMEOUT) -> dict[str, Any]:
    """Verifica una URL con HEAD y fallback ligero GET si el servidor lo rechaza."""
    status: int | None = None
    method_used = "HEAD"
    detail = ""

    try:
        status, method_used = _do_http_probe(url, "HEAD", timeout)
    except urllib.error.HTTPError as exc:
        if exc.code in HEAD_FALLBACK_CODES:
            try:
                status, method_used = _do_http_probe(url, "GET", timeout)
            except urllib.error.HTTPError as exc2:
                status = exc2.code
                method_used = "GET"
                detail = str(exc2.reason or "")
            except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc2:
                return _classify_network_error(url, "GET", exc2)
        else:
            status = exc.code
            detail = str(exc.reason or "")
    except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as exc:
        return _classify_network_error(url, "HEAD", exc)

    if status is not None and 200 <= status < 400:
        categoria = "ok"
    elif status in (401, 403):
        categoria = "restringido"
    elif status is not None and status >= 500:
        categoria = "servidor"
    else:
        categoria = "roto"

    return {
        "url": url,
        "status": status,
        "metodo": method_used,
        "categoria": categoria,
        "detalle": detail[:160],
    }


def _classify_network_error(url: str, method: str, exc: Exception) -> dict[str, Any]:
    reason = getattr(exc, "reason", exc)
    msg = str(reason or exc)
    is_timeout = isinstance(exc, (socket.timeout, TimeoutError)) or isinstance(
        reason, (socket.timeout, TimeoutError)
    ) or "timed out" in msg.lower()
    return {
        "url": url,
        "status": None,
        "metodo": method,
        "categoria": "timeout" if is_timeout else "error_red",
        "detalle": msg[:160],
    }


def check_links(
    link_records: list[dict[str, Any]],
    timeout: int = DEFAULT_LINK_TIMEOUT,
    max_workers: int = DEFAULT_MAX_WORKERS,
) -> list[dict[str, Any]]:
    """Comprueba concurrentemente todos los enlaces únicos (solo HEAD/GET)."""
    if not link_records:
        return []
    results: list[dict[str, Any]] = []
    workers = max(1, min(max_workers, len(link_records)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        future_map = {
            executor.submit(check_single_url, rec["url"], timeout): rec
            for rec in link_records
        }
        for future in concurrent.futures.as_completed(future_map):
            rec = future_map[future]
            try:
                probe = future.result()
            except Exception as exc:  # noqa: BLE001
                probe = {
                    "url": rec["url"],
                    "status": None,
                    "metodo": "HEAD",
                    "categoria": "error_red",
                    "detalle": str(exc)[:160],
                }
            probe["tipo"] = rec["tipo"]
            probe["origenes"] = rec["origenes"]
            results.append(probe)

    results.sort(key=lambda x: (x["categoria"] == "ok", str(x["status"] or 999), x["url"]))
    return results


def analyze_external_domains(link_records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Agrupa dominios externos y señala patrones inusuales o sospechosos."""
    by_domain: dict[str, dict[str, Any]] = {}
    for rec in link_records:
        if rec.get("tipo") != "externo":
            continue
        host = (urllib.parse.urlsplit(rec["url"]).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if not host:
            continue
        entry = by_domain.setdefault(
            host,
            {"dominio": host, "cantidad": 0, "urls": [], "alertas": set()},
        )
        entry["cantidad"] += 1
        entry["urls"].append(rec["url"])

        try:
            ipaddress.ip_address(host)
            entry["alertas"].add("Host es una dirección IP literal")
        except ValueError:
            pass

        if host in SHORTENER_DOMAINS:
            entry["alertas"].add("Acortador de URL")
        if any(host.endswith(tld) for tld in HIGH_RISK_TLDS):
            entry["alertas"].add("TLD de uso frecuente en spam")
        lower_url = rec["url"].lower()
        matched_kw = [kw for kw in SUSPICIOUS_KEYWORDS if kw in lower_url]
        if matched_kw:
            entry["alertas"].add(f"Palabra clave sensible ({', '.join(matched_kw)})")

    domains = [
        {
            "dominio": v["dominio"],
            "cantidad": v["cantidad"],
            "ejemplo": v["urls"][0],
            "alertas": sorted(v["alertas"]),
        }
        for v in by_domain.values()
    ]
    domains.sort(key=lambda d: (len(d["alertas"]) == 0, -d["cantidad"], d["dominio"]))
    return domains


# ---------------------------------------------------------------------------
# 2. Diff de cambios (paginas_limpias_prev.json vs paginas_limpias.json)
# ---------------------------------------------------------------------------

def _page_lines(page: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for bloque in page.get("bloques", []):
        if isinstance(bloque, dict):
            txt = str(bloque.get("texto", "")).strip()
            tipo = str(bloque.get("tipo", "p")).upper()
            if txt:
                lines.append(f"[{tipo}] {txt}")
    return lines


def compute_pages_diff(
    prev_pages_file: Path,
    current_pages: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compara la versión previa de paginas_limpias contra la actual por ID."""
    if not prev_pages_file.is_file():
        return {"disponible": False}

    prev_pages = json.loads(prev_pages_file.read_text(encoding="utf-8-sig"))
    if not isinstance(prev_pages, list):
        return {"disponible": False}

    prev_by_id = {p.get("id"): p for p in prev_pages if isinstance(p, dict)}
    curr_by_id = {p.get("id"): p for p in current_pages if isinstance(p, dict)}

    nuevas = [
        {"id": pid, "titulo": str(p.get("titulo", ""))}
        for pid, p in sorted(curr_by_id.items(), key=lambda x: str(x[0]))
        if pid not in prev_by_id
    ]
    eliminadas = [
        {"id": pid, "titulo": str(p.get("titulo", ""))}
        for pid, p in sorted(prev_by_id.items(), key=lambda x: str(x[0]))
        if pid not in curr_by_id
    ]

    modificadas: list[dict[str, Any]] = []
    for pid in sorted(curr_by_id.keys(), key=lambda x: str(x)):
        if pid not in prev_by_id:
            continue
        old_lines = _page_lines(prev_by_id[pid])
        new_lines = _page_lines(curr_by_id[pid])
        if old_lines == new_lines:
            continue
        agregados: list[str] = []
        eliminados: list[str] = []
        matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)
        for tag, i1, i2, j1, j2 in matcher.get_opcodes():
            if tag in ("replace", "delete"):
                eliminados.extend(old_lines[i1:i2])
            if tag in ("replace", "insert"):
                agregados.extend(new_lines[j1:j2])
        modificadas.append(
            {
                "id": pid,
                "titulo": str(curr_by_id[pid].get("titulo", "")),
                "agregados": agregados,
                "eliminados": eliminados,
            }
        )

    return {
        "disponible": True,
        "nuevas": nuevas,
        "eliminadas": eliminadas,
        "modificadas": modificadas,
    }


# ---------------------------------------------------------------------------
# 3. Consistencia de datos clave con Gemini
# ---------------------------------------------------------------------------

def extract_key_data_snippets(pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Extrae fragmentos candidatos con teléfonos, correos, direcciones, horarios y precios."""
    extracted: list[dict[str, Any]] = []
    for page in pages:
        snippets: list[str] = []
        seen: set[str] = set()
        for bloque in page.get("bloques", []):
            if not isinstance(bloque, dict):
                continue
            texto = str(bloque.get("texto", "")).strip()
            if not texto or texto in seen:
                continue
            tags: list[str] = []
            if EMAIL_RE.search(texto):
                tags.append("correo")
            if PHONE_RE.search(texto):
                tags.append("telefono")
            if PRICE_RE.search(texto):
                tags.append("precio")
            if SCHEDULE_RE.search(texto):
                tags.append("horario")
            if ADDRESS_RE.search(texto):
                tags.append("direccion")
            if tags:
                seen.add(texto)
                snippets.append(f"[{'/'.join(tags)}] {texto}")
        if snippets:
            extracted.append(
                {
                    "id": page.get("id"),
                    "titulo": str(page.get("titulo", "")).strip(),
                    "url": str(page.get("url", "")).strip(),
                    "fragmentos": snippets[:40],
                }
            )
    return extracted


def build_consistency_prompt(key_data: list[dict[str, Any]], site_label: str) -> str:
    """Construye el prompt para detectar contradicciones de datos clave entre páginas."""
    blocks: list[str] = []
    for item in key_data:
        frag_text = "\n".join(f"  - {f}" for f in item["fragmentos"])
        blocks.append(
            f"Página ID {item['id']} ({item['titulo']}) — {item['url']}\n{frag_text}"
        )
    joined = "\n\n".join(blocks)
    return f"""Eres un auditor de calidad y consistencia de datos para el sitio web **{site_label}**.
Revisa únicamente los siguientes fragmentos extraídos automáticamente de distintas páginas del sitio.

=== FRAGMENTOS DE DATOS CLAVE DETECTADOS ===
{joined}

=== TAREA ===
Compara de forma cruzada:
1. Teléfonos / WhatsApp
2. Correos electrónicos
3. Direcciones / sedes / ubicaciones
4. Horarios de atención
5. Precios / tarifas / descuentos / planes

=== REGLAS ESTRICTAS ===
- NO inventes valores, páginas ni contradicciones que no estén en los fragmentos anteriores.
- Si los datos son consistentes en una categoría, indícalo brevemente ("Sin contradicciones detectadas").
- Si detectas diferencias o posibles contradicciones (por ejemplo dos teléfonos, dos tarifas para el mismo servicio, dos horarios distintos), muestra una tabla Markdown `| Categoría | Páginas implicadas | Valores encontrados | Acción sugerida |` marcando `[Revisión manual]` para confirmar cuál es el dato vigente.
- Responde directamente con el análisis en Markdown (sin repetir el título principal `## 4.`).
"""


# ---------------------------------------------------------------------------
# 4. Renderizado y orquestación del reporte de seguridad
# ---------------------------------------------------------------------------

def _escape_md_cell(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def render_security_markdown(
    site_label: str,
    has_links_field: bool,
    link_results: list[dict[str, Any]],
    external_domains: list[dict[str, Any]],
    diff_result: dict[str, Any],
    consistency_md: str,
    key_data_count: int,
) -> str:
    today = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")

    rotos = [r for r in link_results if r["categoria"] in ("roto", "servidor", "timeout", "error_red")]
    restringidos = [r for r in link_results if r["categoria"] == "restringido"]
    ok_count = sum(1 for r in link_results if r["categoria"] == "ok")
    sospechosos = [d for d in external_domains if d["alertas"]]

    lines: list[str] = [
        f"# Reporte de Seguridad Editorial y Anomalías — {site_label}",
        "",
        f"> Generado automáticamente el {today} | Solo lectura (`GET`/`HEAD`) | [Ver Mapa de URLs](mapa_urls.md)",
        "",
        "## 1. Resumen de seguridad y anomalías",
        "",
        "| Indicador | Resultado |",
        "| :--- | :---: |",
        f"| Enlaces únicos verificados | {len(link_results)} |",
        f"| Enlaces OK (`2xx`/`3xx`) | {ok_count} |",
        f"| Enlaces con error (`404`, `5xx`, timeout, red) | {len(rotos)} |",
        f"| Enlaces restringidos (`401`/`403`, posible bot-block) | {len(restringidos)} |",
        f"| Dominios externos detectados (con alertas) | {len(external_domains)} ({len(sospechosos)}) |",
        f"| Páginas con fragmentos de datos clave revisados | {key_data_count} |",
        "",
        "## 2. Verificación de enlaces rotos y dominios externos",
        "",
    ]

    if not has_links_field:
        lines.extend(
            [
                "> **Aviso:** `paginas_limpias.json` aún no contiene la lista `enlaces`. "
                "Ejecuta `python agente_auditor.py --sync --security` para habilitar la verificación real de URLs.",
                "",
            ]
        )

    lines.append(f"### Enlaces con error o inaccesibles ({len(rotos)})")
    if rotos:
        lines.extend(
            [
                "",
                "| URL | Código / Estado | Método | Páginas origen (ID) | Detalle |",
                "| :--- | :--- | :---: | :--- | :--- |",
            ]
        )
        for item in rotos:
            code_txt = str(item["status"]) if item["status"] is not None else item["categoria"]
            origins = ", ".join(f"`{pid}`" for pid in sorted(item["origenes"].keys(), key=str))
            lines.append(
                f"| `{_escape_md_cell(item['url'])}` | {code_txt} | {item['metodo']} | "
                f"{origins} | {_escape_md_cell(item['detalle'])} |"
            )
    else:
        lines.append("- No se detectaron enlaces rotos ni errores de red.")

    if restringidos:
        lines.extend(
            [
                "",
                f"### Enlaces restringidos (`401`/`403`) para revisión manual ({len(restringidos)})",
                "",
            ]
        )
        for item in restringidos:
            origins = ", ".join(f"`{pid}`" for pid in sorted(item["origenes"].keys(), key=str))
            lines.append(f"- HTTP `{item['status']}` — `{item['url']}` (IDs: {origins}) `[Revisión manual]`")

    lines.extend(["", f"### Dominios externos detectados ({len(external_domains)})"])
    if external_domains:
        lines.extend(
            [
                "",
                "| Dominio | Enlaces | Alertas | Ejemplo |",
                "| :--- | :---: | :--- | :--- |",
            ]
        )
        for dom in external_domains:
            alertas_txt = "; ".join(dom["alertas"]) if dom["alertas"] else "Sin alertas"
            lines.append(
                f"| `{dom['dominio']}` | {dom['cantidad']} | "
                f"{_escape_md_cell(alertas_txt)} | `{_escape_md_cell(dom['ejemplo'])}` |"
            )
    else:
        lines.append("- No se registraron dominios externos en el contenido.")

    lines.extend(["", "## 3. Diff de cambios de contenido", ""])
    if not diff_result.get("disponible"):
        lines.append(
            "- No existe una versión previa (`paginas_limpias_prev.json`). "
            "En la próxima sincronización (`--sync`) se creará automáticamente para habilitar comparaciones de cambios."
        )
    else:
        nuevas = diff_result["nuevas"]
        eliminadas = diff_result["eliminadas"]
        modificadas = diff_result["modificadas"]
        lines.append(
            f"- **Nuevas:** {len(nuevas)} | **Eliminadas:** {len(eliminadas)} | **Modificadas:** {len(modificadas)}"
        )
        if nuevas:
            lines.append("\n### Páginas nuevas")
            for p in nuevas:
                lines.append(f"- `{p['id']}` — {p['titulo']}")
        if eliminadas:
            lines.append("\n### Páginas eliminadas")
            for p in eliminadas:
                lines.append(f"- `{p['id']}` — {p['titulo']}")
        if modificadas:
            lines.append("\n### Páginas con texto agregado o eliminado")
            for p in modificadas:
                lines.append(f"\n#### {p['titulo']} (ID `{p['id']}`)")
                for txt in p["eliminados"][:25]:
                    lines.append(f"- **Eliminado:** {txt}")
                for txt in p["agregados"][:25]:
                    lines.append(f"- **Agregado:** {txt}")
                extra_del = max(0, len(p["eliminados"]) - 25)
                extra_add = max(0, len(p["agregados"]) - 25)
                if extra_del or extra_add:
                    lines.append(
                        f"- *... ({extra_del} línea(s) eliminada(s) y {extra_add} agregada(s) adicionales omitidas).* "
                    )
        if not nuevas and not eliminadas and not modificadas:
            lines.append("- Sin cambios textuales respecto a `paginas_limpias_prev.json`.")

    lines.extend(
        [
            "",
            "## 4. Consistencia de datos clave (teléfonos, correos, direcciones, horarios y precios)",
            "",
            consistency_md.strip(),
            "",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def generate_security_report(
    pages_file: Path,
    prev_pages_file: Path,
    output_file: Path,
    config_file: Path,
    api_key_loader: Callable[[Path], str],
    gemini_caller: Callable[..., tuple[str, str]],
    model: str,
    provider_mode: str = "auto",
    site_name: str | None = None,
    dry_run: bool = False,
    link_timeout: int = DEFAULT_LINK_TIMEOUT,
) -> int:
    """Ejecuta el módulo de seguridad y genera reporte_seguridad.md en UTF-8 sin BOM."""
    if not pages_file.is_file():
        raise FileNotFoundError(f"No se encontró el archivo de páginas: {pages_file}")

    pages = json.loads(pages_file.read_text(encoding="utf-8-sig"))
    if not isinstance(pages, list):
        raise ValueError(f"Se esperaba una lista de páginas en {pages_file}.")

    has_links_field = any("enlaces" in p for p in pages)
    link_records = collect_unique_links(pages)
    diff_result = compute_pages_diff(prev_pages_file, pages)
    key_data = extract_key_data_snippets(pages)
    total_snippets = sum(len(item["fragmentos"]) for item in key_data)

    if dry_run:
        diff_status = (
            f"disponible (nuevas={len(diff_result['nuevas'])}, "
            f"eliminadas={len(diff_result['eliminadas'])}, "
            f"modificadas={len(diff_result['modificadas'])})"
            if diff_result.get("disponible")
            else "sin paginas_limpias_prev.json"
        )
        print(
            f"Seguridad (--dry-run): {len(link_records)} enlace(s) único(s) a verificar, "
            f"diff={diff_status}, {len(key_data)} página(s) / {total_snippets} fragmento(s) "
            f"de datos clave -> {output_file}. No se hicieron peticiones HTTP ni llamadas a Gemini."
        )
        return 0

    site_label = site_name.strip() if site_name and site_name.strip() else Path.cwd().name

    print(f"Verificando {len(link_records)} enlace(s) único(s) (HEAD/GET, solo lectura)...")
    link_results = check_links(link_records, timeout=link_timeout)
    external_domains = analyze_external_domains(link_records)

    consistency_rc = 0
    if not key_data:
        consistency_md = "No se detectaron fragmentos de teléfonos, correos, direcciones, horarios ni precios en las páginas."
    else:
        try:
            api_key = api_key_loader(config_file)
            prompt = build_consistency_prompt(key_data, site_label)
            print(
                f"Analizando consistencia de datos clave en {len(key_data)} página(s) "
                f"({total_snippets} fragmentos) con Gemini ({model})..."
            )
            consistency_md, used_provider = gemini_caller(
                prompt=prompt,
                api_key=api_key,
                model=model,
                timeout=180,
                provider_mode=provider_mode,
            )
            print(f"  OK ({used_provider}) -> Consistencia de datos clave analizada.")
        except Exception as exc:  # noqa: BLE001 - preserva secciones locales si falla Gemini
            consistency_rc = 1
            consistency_md = (
                f"> **Advertencia:** No fue posible completar la revisión con Gemini: {exc}"
            )
            print(f"  ERROR en revisión de consistencia (Gemini): {exc}")

    markdown = render_security_markdown(
        site_label=site_label,
        has_links_field=has_links_field,
        link_results=link_results,
        external_domains=external_domains,
        diff_result=diff_result,
        consistency_md=consistency_md,
        key_data_count=len(key_data),
    )
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(markdown, encoding="utf-8", newline="\n")
    print(f"OK -> Reporte de seguridad guardado en {output_file}")
    return consistency_rc
