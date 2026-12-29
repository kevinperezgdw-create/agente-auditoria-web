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
- Existen `guia_tono.md` y credenciales válidas en variables de entorno (`GEMINI_API_KEY`, `WP_URL`, `WP_USER`, `WP_APP_PASSWORD`) o en `config.json` (nunca imprimir su contenido).
- Para replicar en otro sitio WordPress, copiar `config.example.json` a `config.json` y completar los valores reales (manteniendo `config.json` fuera de Git).
- `config.json` está listado en `.gitignore`.
- Si se ejecuta sin `--sync`, debe existir `paginas_limpias.json` en la raíz del workspace.

## 2. Sincronización y detección incremental (simulación en seco)
Descargar cambios desde WordPress en modo **solo lectura (`GET`)**, actualizar `paginas_limpias.json` en UTF-8 sin BOM y comparar `id` y `ultima_modificacion` contra `estado_monitoreo.json` sin consumir cuota de Gemini:

```powershell
python agente_auditor.py --sync --incremental --dry-run
```

*(Para simular usando únicamente el `paginas_limpias.json` local, omitir `--sync`.)*

Confirmar la lista de páginas clasificadas como:
- `nueva`: su `id` no existe en `estado_monitoreo.json`.
- `modificada`: su `ultima_modificacion` cambió respecto al registro guardado.

Las páginas sin cambios se omiten automáticamente.

## 3. Ejecución de auditoría
- **Flujo incremental estándar con sincronización desde WordPress** (solo páginas nuevas o modificadas):
  ```powershell
  python agente_auditor.py --sync --incremental
  ```
- **Flujo incremental local** (sin descargar nuevamente desde WordPress):
  ```powershell
  python agente_auditor.py --incremental
  ```
- **Ejecución focalizada por ID(s)** (pruebas piloto o reauditoría puntual):
  ```powershell
  python agente_auditor.py --ids 4739
  ```

Opciones útiles:
- `--model gemini-3.5-flash-lite` (modelo por defecto).
- `--delay 4` (pausa en segundos entre solicitudes).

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
3. Confirmar que no se modificó `guia_tono.md`, no se expusieron credenciales y no se realizó ninguna escritura en WordPress.

## 6. Arquitectura modular y replicación en otros sitios
El módulo `wp_extractor.py` está integrado con `load_pages` en `agente_auditor.py` usando únicamente librería estándar de Python:
- Ejecuta peticiones estrictamente de **solo lectura (`GET`)** contra `/wp-json/wp/v2/pages?per_page=100&status=publish`, manejando paginación con `X-WP-TotalPages`.
- Extrae encabezados (`h1`-`h6`), párrafos (`p`), listas (`li`) y botones CTA de Elementor (`a.elementor-button` como `boton_cta`), decodificando entidades HTML y guardando `paginas_limpias.json` en UTF-8 sin BOM.
- Para replicar en otro sitio: crear un nuevo `config.json` a partir de `config.example.json`, ajustar `guia_tono.md` a la marca y ejecutar `python agente_auditor.py --sync --incremental --dry-run`.
