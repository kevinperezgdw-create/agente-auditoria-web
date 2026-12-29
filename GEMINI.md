# Reglas del Workspace: agente-auditoria-web (Auditoría Editorial WordPress + Elementor)

Estas reglas son obligatorias para cualquier tarea, script o auditoría ejecutada dentro de este workspace.

## 1. Referencia editorial obligatoria
- `guia_tono.md` es la fuente única de voz, identidad de marca y estilo editorial del sitio en auditoría.
  - Respetar estrictamente el emisor, el tratamiento al receptor (tú/usted/vos) y los términos o lemas propios definidos en `guia_tono.md`, evitando mezclar niveles de formalidad en una misma página.
- **Prohibido modificar `guia_tono.md`** salvo solicitud explícita del usuario.

## 2. Formato obligatorio de los reportes
- Todo reporte editorial debe guardarse en `reportes/<id>_<titulo>.md` en codificación **UTF-8 sin BOM**.
- Cada reporte debe contener exactamente estas **3 secciones completas**:
  1. `### 1. Diagnóstico general`
     - Alineación con la voz de marca y errores críticos (ortografía, texto placeholder o repetido, datos desactualizados, mezclas de tú/usted).
  2. `### 2. Tabla comparativa de mejoras editoriales`
     - Tabla Markdown con las columnas: `| Sección / Bloque | Texto original | Propuesta mejorada | Motivo del cambio |`
  3. `### 3. Ajustes de estructura y jerarquía en Elementor (SEO)`
     - Recomendaciones concretas de etiquetas HTML (`H1`, `H2`, `H3`, `P`) para mejorar jerarquía, semántica y legibilidad.

## 3. Integridad de datos institucionales y técnicos
- Nunca inventar datos institucionales, cifras, testimonios, fechas ni nombres propios.
- Nunca alterar términos protegidos definidos en `guia_tono.md`, referentes técnicos o institucionales, normas/leyes, nombres legales ni fechas históricas sin marcarlos explícitamente como `[Revisión manual]`.

## 4. Política de solo lectura en WordPress
- Solo se permiten operaciones de **lectura** (`GET`, por ejemplo `/wp-json/wp/v2/pages`).
- Queda estrictamente **prohibido** ejecutar peticiones de escritura (`POST`, `PUT`, `PATCH`, `DELETE`) contra WordPress.

## 5. Seguridad y protección de credenciales
- Nunca imprimir, registrar en logs, mostrar en consola, incluir en reportes/Walkthroughs ni versionar en Git el contenido de `config.json`, la variable `GEMINI_API_KEY` ni claves en parámetros de URL (`?key=...`).
- Enviar siempre la clave mediante la cabecera HTTP `x-goog-api-key`.
- Mantener `config.json` y archivos `.env*` incluidos en `.gitignore`.
