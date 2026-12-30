---
name: monitoreo-editorial
description: >-
  Ejecuta el flujo repetible de monitoreo y auditoría editorial incremental para
  páginas de WordPress + Elementor usando estado_monitoreo.json, guia_tono.md y
  agente_auditor.py, auditando únicamente páginas nuevas o modificadas.
---

# Monitoreo y Auditoría Editorial Incremental

Procedimiento estándar para detectar y auditar únicamente páginas nuevas o modificadas de WordPress + Elementor, manteniendo un registro persistente en `estado_monitoreo.json`.

## 1. Prerrequisitos
Verificar sin exponer valores secretos:
- Para gestionar varios sitios desde una misma instalación, crear cada espacio con:
  ```powershell
  python agente_auditor.py --init-site <nombre>
  ```
  Esto crea `sitios/<nombre>/` copiando `config.example.json` → `config.json` y `guia_tono.md` (sin sobrescribir archivos existentes).
- Existen `guia_tono.md` y credenciales válidas en variables de entorno (`GEMINI_API_KEY`, `WP_URL`, `WP_USER`, `WP_APP_PASSWORD`) —que siempre tienen prioridad para despliegues en nube— o en `sitios/<nombre>/config.json` (o `config.json` en raíz si no se usa `--site`). Nunca imprimir su contenido.
- `sitios/` y `config.json` están listados en `.gitignore`.
- Si se ejecuta sin `--sync`, debe existir `sitios/<nombre>/paginas_limpias.json` (o `paginas_limpias.json` en raíz).

## 2. Sincronización y detección incremental (simulación en seco)
Descargar cambios desde WordPress en modo **solo lectura (`GET`)**, actualizar `paginas_limpias.json` en UTF-8 sin BOM y comparar `id` y `ultima_modificacion` contra `estado_monitoreo.json` sin consumir cuota de Gemini:

```powershell
python agente_auditor.py --site <nombre> --sync --incremental --dry-run
```

*(Para sincronizar solo páginas sin auditar, puede usarse `python wp_extractor.py --site <nombre>`. Para operar sobre la raíz del proyecto, omitir `--site <nombre>`. Para simular usando únicamente el JSON local, omitir `--sync`.)*

Confirmar la lista de páginas clasificadas como:
- `nueva`: su `id` no existe en `estado_monitoreo.json`.
- `modificada`: su `ultima_modificacion` cambió respecto al registro guardado.

Las páginas sin cambios se omiten automáticamente.

## 3. Ejecución de auditoría
- **Flujo incremental estándar con sincronización desde WordPress** (solo páginas nuevas o modificadas):
  ```powershell
  python agente_auditor.py --site <nombre> --sync --incremental
  ```
- **Flujo incremental local** (sin descargar nuevamente desde WordPress):
  ```powershell
  python agente_auditor.py --site <nombre> --incremental
  ```
- **Ejecución focalizada por ID(s)** (pruebas piloto o reauditoría puntual):
  ```powershell
  python agente_auditor.py --site <nombre> --ids 4739
  ```
- **Solo consolidar el resumen ejecutivo** (sin re-auditar páginas ni consultar WordPress):
  ```powershell
  python agente_auditor.py --site <nombre> --summary --dry-run
  python agente_auditor.py --site <nombre> --summary
  ```
- **Omitir el resumen ejecutivo automático** durante una auditoría:
  ```powershell
  python agente_auditor.py --site <nombre> --sync --incremental --no-summary
  ```
- **Generar Mapa de URLs contextuales** (100 % Python estándar, `0` consumo de Gemini):
  ```powershell
  python agente_auditor.py --site <nombre> --url-map --dry-run
  python agente_auditor.py --site <nombre> --sync --url-map
  ```
- **Congelar Línea Base inmutable** (sin sobrescribir si ya existe en `historial/linea_base/`):
  ```powershell
  python agente_auditor.py --site <nombre> --freeze-baseline --dry-run
  python agente_auditor.py --site <nombre> --freeze-baseline
  ```
- **Ejecutar Seguridad editorial y anomalías** (incluye `mapa_urls.md`, verificador `HEAD`/`GET` de enlaces rotos, diff contra `paginas_limpias_prev.json` y consistencia de datos clave con Gemini):
  ```powershell
  python agente_auditor.py --site <nombre> --security --dry-run
  python agente_auditor.py --site <nombre> --sync --security
  ```
*(Omitir `--site <nombre>` para operar sobre los archivos en la raíz del proyecto. Sin `--dry-run` ni `--no-summary`, el resumen ejecutivo se genera automáticamente cuando se audita al menos 1 página o cuando falta `resumen_ejecutivo_sitio.md` y existen reportes en `reportes/`.)*

Opciones útiles:
- `--model gemini-3.5-flash-lite` (modelo por defecto).
- `--delay 4` (pausa en segundos entre solicitudes).
- `--summary` / `--no-summary` (mutuamente excluyentes).
- `--summary-file <ruta>` (ruta de salida personalizada para `resumen_ejecutivo_sitio.md`).

## 4. Esquema y actualización de `estado_monitoreo.json`
El archivo se almacena en UTF-8 sin BOM con la estructura:

```json
{
  "ultima_ejecucion": "ISO-8601",
  "paginas": {
    "4739": {
      "id": 4739,
      "titulo": "Página de ejemplo",
      "url": "https://tusitio.com/ejemplo/",
      "ultima_modificacion": "2026-10-14T13:57:11",
      "ultima_auditoria": "ISO-8601",
      "archivo_reporte": "reportes/4739_Página de ejemplo.md",
      "modelo": "gemini-3.5-flash-lite"
    }
  }
}
```

**Regla de actualización:** una página solo se agrega o actualiza en `estado_monitoreo.json` después de que su reporte haya sido guardado correctamente en UTF-8 y haya pasado la validación de las 3 secciones obligatorias.

## 5. Verificación posterior
1. Confirmar que cada reporte `reportes/<id>_<titulo>.md` exista en UTF-8 válido (sin BOM ni caracteres `\ufffd`).
2. Confirmar que incluya las 3 secciones obligatorias:
   - `### 1. Diagnóstico general`
   - `### 2. Tabla comparativa de mejoras editoriales`
   - `### 3. Ajustes de estructura y jerarquía en Elementor (SEO)`
3. Si se generó o actualizó `resumen_ejecutivo_sitio.md`, confirmar que esté en UTF-8 sin BOM, incluya Prioridad Alta, Prioridad Media, Prioridad Baja/SEO y el consolidado de `[Revisión manual]`, y que los enlaces `[Ver reporte](reportes/...)` correspondan a archivos existentes en `reportes/`.
4. Si se ejecutaron `--url-map` o `--security`, confirmar que `mapa_urls.md` y `reporte_seguridad.md` existan en UTF-8 sin BOM (aparecen automáticamente en el menú lateral del visor local cuando existen en la carpeta del sitio).
5. En reauditorías comparativas, confirmar que la versión previa haya quedado archivada en `historial/reportes/<id>_v<N>_<YYYY-MM-DD>.md`, que el nuevo reporte incluya `### 0. Verificación de correcciones` (`✅ Corregido`, `⚠️ Parcial`, `❌ Pendiente`, `🆕 Nuevo`) con códigos `H-01`+, y que `estado_monitoreo.json` actualice `version` y `verificacion`.
6. Confirmar que no se modificó `guia_tono.md`, no se expusieron credenciales y no se realizó ninguna escritura en WordPress.

## 6. Arquitectura modular y replicación en otros sitios
El módulo `wp_extractor.py` está integrado con `load_pages` en `agente_auditor.py` usando únicamente librería estándar de Python:
- Ejecuta peticiones estrictamente de **solo lectura (`GET`)** contra `/wp-json/wp/v2/pages?per_page=100&status=publish`, manejando paginación con `X-WP-TotalPages`.
- Extrae encabezados (`h1`-`h6`), párrafos (`p`), listas (`li`) y botones CTA de Elementor (`a.elementor-button` como `boton_cta`), decodificando entidades HTML y guardando `paginas_limpias.json` en UTF-8 sin BOM.
- Para agregar un nuevo sitio: ejecutar `python agente_auditor.py --init-site <nombre>`, completar `sitios/<nombre>/config.json` (o variables de entorno), personalizar `sitios/<nombre>/guia_tono.md` y ejecutar `python agente_auditor.py --site <nombre> --sync --incremental --dry-run`.
