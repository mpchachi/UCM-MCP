# UCM-MCP · Campus Virtual de la UCM para Claude

Servidor [MCP](https://modelcontextprotocol.io) que conecta Claude (Claude Code, Claude Desktop…) con el **Campus Virtual de la UCM** (Moodle, `cvdof.ucm.es`). Con él puedes preguntarle a Claude cosas como:

- "¿Qué entregas tengo esta semana?"
- "Resúmeme los apuntes del tema 3 de Redes"
- "¿Qué nota tengo en la práctica 2?"
- "¿Hay avisos nuevos en el foro de Sistemas Operativos?"

Usa la misma API que la app oficial de Moodle, con **tu propio token**: cada persona ve solo sus asignaturas y nada sale de tu ordenador salvo las peticiones al campus.

## Tools disponibles

| Tool | Qué hace |
|---|---|
| `list_courses` | Asignaturas en las que estás matriculado |
| `get_course_contents` | Secciones, recursos y archivos de una asignatura |
| `get_assignments` | Tareas y su estado de entrega |
| `get_upcoming_deadlines` | Próximos plazos (calendario de Moodle) |
| `get_grades` | Calificaciones de una asignatura |
| `get_forum_posts` | Mensajes de un foro / tablón de anuncios |
| `download_file` | Descarga un archivo del campus (y extrae el texto si es PDF) |
| `list_api_functions` / `probe_api_function` / `call_api` | Acceso genérico a cualquier otra función de la API de Moodle |

## Instalación

### 1. Requisitos

- [uv](https://docs.astral.sh/uv/) (gestiona Python y dependencias solo):
  ```bash
  curl -LsSf https://astral.sh/uv/install.sh | sh
  ```
- Claude Code o Claude Desktop.

### 2. Clonar el repo

```bash
git clone https://github.com/mpchachi/UCM-MCP.git
cd UCM-MCP
uv sync
cp .env.example .env
```

### 3. Conseguir tu token del campus

La UCM entra por SSO, así que no hay usuario/contraseña que poner: el token se captura del mismo flujo que usa la app móvil.

```bash
uv run get_token.py
```

El script te guía paso a paso:

1. **Abre las DevTools del navegador antes de iniciar sesión** (`Cmd+Option+I` en Mac, `F12` en Windows/Linux) → pestaña **Console** (o **Network** con "Preserve log").
2. Se abre una URL del campus: inicia sesión con tu cuenta UCM.
3. Al terminar, el navegador intenta abrir `moodlemobile://token=...` y falla. En la consola verás algo como `Failed to launch 'moodlemobile://token=XXXX...'`. **Copia esa URL entera** y pégala en la terminal.

Se guarda en `.env` (permisos 600) y comprueba que funciona. Para verificarlo más tarde:

```bash
uv run get_token.py --check
```

> ⚠️ El token da acceso a tu cuenta del campus. **No lo compartas ni subas tu `.env`** (ya está en `.gitignore`). Si caduca o deja de funcionar, repite este paso.

### 4. Conectarlo a Claude

**Claude Code** (desde la carpeta del repo):

```bash
claude mcp add ucm-campus --scope user -- uv run --directory "$(pwd)" server.py
```

**Claude Desktop**: edita `claude_desktop_config.json` (Ajustes → Desarrollador → Editar configuración) y añade:

```json
{
  "mcpServers": {
    "ucm-campus": {
      "command": "/RUTA/ABSOLUTA/A/uv",
      "args": ["run", "--directory", "/RUTA/ABSOLUTA/A/UCM-MCP", "server.py"]
    }
  }
}
```

(`which uv` te da la ruta de `uv`). Reinicia Claude y prueba: *"lista mis asignaturas del campus"*.

## Configuración opcional (`.env`)

| Variable | Para qué |
|---|---|
| `MOODLE_EXCLUDE_COURSES` | Ids de asignaturas a ocultar, separados por comas (p. ej. grupos en los que no estás) |
| `MOODLE_DOWNLOAD_DIR` | Dónde se guardan las descargas (por defecto `~/ucm-campus`) |
| `MOODLE_CACHE_TTL` | Segundos de caché (por defecto 3600) |

## Extra: resumen diario por e-mail

`daily_digest.py` te manda cada mañana un correo con plazos próximos, notas nuevas, avisos de foros, material nuevo y (opcional) cuánto necesitas sacar para llegar a tu media objetivo.

1. Rellena en `.env` la sección SMTP (`SMTP_USER`, `DIGEST_TO`…). Con Gmail necesitas una [contraseña de aplicación](https://myaccount.google.com/apppasswords) y guardarla con:
   ```bash
   uv run daily_digest.py --set-password
   ```
2. *(Opcional)* Media: descarga tu certificado académico en PDF, ponlo en la ruta de `CERTIFICADO_PDF` y ajusta `GPA_GOAL`. Si no lo pones, el correo sale igual con un aviso.
3. *(Opcional)* Exámenes que no están en Moodle: copia `eval_calendar.example.json` a `data/eval_calendar.json` y rellénalo.
4. Pruébalo sin enviar:
   ```bash
   uv run daily_digest.py --dry-run   # genera data/last_digest.html
   ```
5. Programarlo cada día a las 7:30:
   - **macOS**: copia `es.ucm.campus-digest.plist.example` a `~/Library/LaunchAgents/es.ucm.campus-digest.plist`, cambia las rutas y ejecuta `launchctl load ~/Library/LaunchAgents/es.ucm.campus-digest.plist`.
   - **Linux**: `crontab -e` → `30 7 * * * /ruta/a/uv run --directory /ruta/a/UCM-MCP daily_digest.py`

El estado (qué has visto ya) se guarda en `data/`, que no se sube al repo.

## Problemas comunes

- **`invalidtoken` / `accessexception`** → token caducado: `uv run get_token.py`.
- **No veo el `moodlemobile://` en la consola** → tenías que abrir las DevTools *antes* de iniciar sesión. Ciérralas, vuelve a ejecutar el script y repite.
- **Salen asignaturas que no son tuyas / de grupos ajenos** → añade sus ids a `MOODLE_EXCLUDE_COURSES`.
- **Claude no ve las tools** → revisa que la ruta de `--directory` sea absoluta y reinicia Claude.

## Privacidad

Todo corre en local. Nada de tu `.env`, `.cache/`, `data/` ni descargas va al repositorio. Si haces un fork o PR, revisa `git status` antes de hacer commit.
