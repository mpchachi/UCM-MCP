"""MCP server for the UCM Campus Virtual (Moodle Web Services)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
from mcp.server.mcpserver import MCPServer
from pypdf import PdfReader

from moodle import Moodle, MoodleError, clean_html, fmt_ts

logging.getLogger("httpx").setLevel(logging.WARNING)

MAX_PDF_CHARS = 100_000
MAX_RESPONSE_CHARS = 100_000

mcp = MCPServer(
    "ucm-campus",
    instructions=(
        "Acceso al Campus Virtual de la UCM (Moodle). Usa las tools específicas para "
        "asignaturas, contenidos, entregas, plazos, notas y foros. Para cualquier otra cosa, "
        "busca con list_api_functions, comprueba parámetros con probe_api_function y llama "
        "con call_api. Las fechas están en hora local."
    ),
)
moodle = Moodle()


def _now() -> int:
    return int(time.time())


# ---------------------------------------------------------------- layer 1: specific tools


@mcp.tool()
async def list_courses(only_current: bool = True, refresh: bool = False) -> list[dict]:
    """Lista las asignaturas en las que estás matriculado.

    only_current: solo las del curso en vigor (fecha de inicio pasada y fin futura o sin fin).
    Se omiten los ids de MOODLE_EXCLUDE_COURSES (.env), p. ej. grupos en los que no estás.
    refresh: ignora la caché.
    """
    courses = await moodle.call("core_enrol_get_users_courses", {"userid": await moodle.userid()},
                                cache=True, refresh=refresh)
    now = _now()
    excluded = {int(x) for x in re.findall(r"\d+", os.getenv("MOODLE_EXCLUDE_COURSES", ""))}
    out = []
    for c in courses:
        if c["id"] in excluded:
            continue
        start, end = c.get("startdate") or 0, c.get("enddate") or 0
        if only_current and not (start <= now and (end == 0 or end >= now)):
            continue
        out.append({
            "id": c["id"],
            "name": clean_html(c.get("fullname")),
            "shortname": c.get("shortname"),
            "start": fmt_ts(start),
            "end": fmt_ts(end),
            "progress": c.get("progress"),
            "last_access": fmt_ts(c.get("lastaccess")),
            "hidden": bool(c.get("hidden")),
        })
    return sorted(out, key=lambda c: c["name"])


@mcp.tool()
async def get_course_contents(course_id: int, include_descriptions: bool = False,
                              refresh: bool = False) -> list[dict]:
    """Secciones y recursos de una asignatura, con URLs de los ficheros (para download_file).

    El campo 'instance' de cada módulo es el id específico (p. ej. forum_id para get_forum_posts).
    """
    sections = await moodle.call("core_course_get_contents", {"courseid": course_id},
                                 cache=True, refresh=refresh)
    out = []
    for s in sections:
        modules = []
        for m in s.get("modules", []):
            if not m.get("uservisible", True):
                continue
            mod: dict[str, Any] = {
                "cmid": m["id"],
                "instance": m.get("instance"),
                "type": m.get("modname"),
                "name": clean_html(m.get("name")),
                "url": m.get("url"),
            }
            if include_descriptions and m.get("description"):
                mod["description"] = clean_html(m["description"])
            files = [
                {
                    "filename": f.get("filename"),
                    "fileurl": f.get("fileurl"),
                    "size": f.get("filesize"),
                    "modified": fmt_ts(f.get("timemodified")),
                    "mimetype": f.get("mimetype"),
                }
                for f in m.get("contents", []) or []
                if f.get("type") == "file"
            ]
            if m.get("modname") == "url":
                mod["external_url"] = next((f.get("fileurl") for f in m.get("contents", []) or []), None)
            elif files:
                mod["files"] = files
            modules.append(mod)
        section: dict[str, Any] = {"section": s.get("section"), "name": clean_html(s.get("name"))}
        if include_descriptions and s.get("summary"):
            section["summary"] = clean_html(s["summary"])
        section["modules"] = modules
        if modules or section.get("summary"):
            out.append(section)
    return out


async def _submission_status(assign_id: int, refresh: bool) -> dict:
    try:
        st = await moodle.call("mod_assign_get_submission_status", {"assignid": assign_id},
                               cache=True, refresh=refresh)
    except MoodleError as e:
        return {"error": str(e)}
    attempt = st.get("lastattempt") or {}
    sub = attempt.get("submission") or attempt.get("teamsubmission") or {}
    feedback = st.get("feedback") or {}
    return {
        "submission": sub.get("status", "nosubmission"),
        "submitted_at": fmt_ts(sub.get("timemodified")) if sub.get("status") == "submitted" else None,
        "grading": attempt.get("gradingstatus"),
        "can_edit": attempt.get("canedit"),
        "grade": clean_html(feedback.get("gradefordisplay")) or None,
    }


@mcp.tool()
async def get_assignments(course_id: int | None = None, include_status: bool = True,
                          only_pending: bool = False, include_intro: bool = False,
                          refresh: bool = False) -> list[dict]:
    """Tareas (mod_assign) con fecha de entrega y estado de tu entrega.

    course_id: una asignatura; si se omite, todas tus asignaturas actuales.
    only_pending: solo tareas sin entregar cuya fecha límite no ha pasado.
    """
    if course_id is None:
        course_ids = [c["id"] for c in await list_courses(only_current=True)]
    else:
        course_ids = [course_id]
    data = await moodle.call("mod_assign_get_assignments", {"courseids": course_ids},
                             cache=True, refresh=refresh)
    now = _now()
    items = []
    for course in data.get("courses", []):
        for a in course.get("assignments", []):
            item: dict[str, Any] = {
                "id": a["id"],
                "cmid": a.get("cmid"),
                "course": clean_html(course.get("fullname")),
                "course_id": course.get("id"),
                "name": clean_html(a.get("name")),
                "opens": fmt_ts(a.get("allowsubmissionsfromdate")),
                "due": fmt_ts(a.get("duedate")),
                "cutoff": fmt_ts(a.get("cutoffdate")),
                "_due_ts": a.get("duedate") or 0,
            }
            if include_intro:
                item["intro"] = clean_html(a.get("intro"))
            items.append(item)

    if include_status or only_pending:
        sem = asyncio.Semaphore(8)

        async def fill(item: dict) -> None:
            async with sem:
                item["status"] = await _submission_status(item["id"], refresh)

        await asyncio.gather(*(fill(i) for i in items))

    if only_pending:
        items = [i for i in items
                 if i["status"].get("submission") != "submitted"
                 and (i["_due_ts"] == 0 or i["_due_ts"] >= now)]
    items.sort(key=lambda i: (i["_due_ts"] == 0, i["_due_ts"]))
    for i in items:
        del i["_due_ts"]
    return items


@mcp.tool()
async def get_upcoming_deadlines(days: int = 30, limit: int = 50) -> list[dict]:
    """Próximos eventos con acción pendiente (entregas, cuestionarios…) de la línea de tiempo."""
    now = _now()
    data = await moodle.call("core_calendar_get_action_events_by_timesort", {
        "timesortfrom": now - 86400,  # include things due earlier today
        "timesortto": now + days * 86400,
        "limitnum": min(limit, 50),
    })
    out = []
    for e in data.get("events", []):
        action = e.get("action") or {}
        out.append({
            "name": clean_html(e.get("name")),
            "course": clean_html((e.get("course") or {}).get("fullname")),
            "course_id": (e.get("course") or {}).get("id"),
            "type": e.get("modulename"),
            "when": fmt_ts(e.get("timesort")),
            "overdue": bool(e.get("overdue")) or (e.get("timesort") or 0) < now,
            "action": clean_html(action.get("name")) or None,
            "actionable": action.get("actionable"),
            "url": e.get("url"),
        })
    return out


@mcp.tool()
async def get_grades(course_id: int, refresh: bool = False) -> dict:
    """Calificaciones de una asignatura (libro de calificaciones del alumno)."""
    data = await moodle.call("gradereport_user_get_grade_items",
                             {"courseid": course_id, "userid": await moodle.userid()},
                             cache=True, refresh=refresh)
    usergrades = data.get("usergrades") or [{}]
    ug = usergrades[0]
    items = []
    for g in ug.get("gradeitems", []):
        name = g.get("itemname") or ("Total de la asignatura" if g.get("itemtype") == "course" else None)
        items.append({
            "item": clean_html(name),
            "type": g.get("itemmodule") or g.get("itemtype"),
            "grade": g.get("gradeformatted") or None,
            "range": g.get("rangeformatted"),
            "percentage": g.get("percentageformatted") or None,
            "weight": g.get("weightformatted") or None,
            "feedback": clean_html(g.get("feedback")) or None,
            "graded": fmt_ts(g.get("gradedategraded")),
        })
    return {"course": ug.get("courseid", course_id), "items": items}


@mcp.tool()
async def get_forum_posts(forum_id: int, page: int = 0, per_page: int = 20,
                          full_message: bool = True) -> list[dict]:
    """Debates de un foro (forum_id = campo 'instance' del módulo forum en get_course_contents).

    Para respuestas de un debate concreto: call_api('mod_forum_get_discussion_posts', {'discussionid': id}).
    """
    data = await moodle.call("mod_forum_get_forum_discussions", {
        "forumid": forum_id, "page": page, "perpage": per_page,
    })
    out = []
    for d in data.get("discussions", []):
        msg = clean_html(d.get("message"))
        out.append({
            "discussion_id": d.get("discussion"),
            "subject": clean_html(d.get("subject") or d.get("name")),
            "author": d.get("userfullname"),
            "created": fmt_ts(d.get("created")),
            "modified": fmt_ts(d.get("timemodified")),
            "replies": d.get("numreplies"),
            "pinned": d.get("pinned"),
            "message": msg if full_message else msg[:300],
            "attachments": [a.get("fileurl") for a in d.get("attachments") or []] or None,
        })
    return out


def _safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip(" .")
    return name or "fichero"


@mcp.tool()
async def download_file(file_url: str, subfolder: str = "") -> dict:
    """Descarga un fichero del campus (pluginfile.php) a MOODLE_DOWNLOAD_DIR.

    Si es PDF, devuelve además el texto extraído (máx. 100.000 caracteres).
    subfolder: subcarpeta opcional (p. ej. el nombre corto de la asignatura).
    """
    url = moodle.authed_file_url(file_url)
    target_dir = moodle.download_dir
    if subfolder:
        target_dir = target_dir / _safe_name(subfolder)
    target_dir.mkdir(parents=True, exist_ok=True)

    async with moodle.client.stream("GET", url) as resp:
        resp.raise_for_status()
        ctype = resp.headers.get("content-type", "")
        if "application/json" in ctype:
            body = json.loads(await resp.aread())
            raise MoodleError(body.get("errorcode", "unknown"), body.get("message", ""), "download_file")
        cd = resp.headers.get("content-disposition", "")
        m = re.search(r"filename\*=UTF-8''([^;]+)|filename=\"?([^\";]+)", cd)
        filename = unquote(m.group(1) or m.group(2)) if m else unquote(httpx.URL(file_url).path.rsplit("/", 1)[-1])
        path = target_dir / _safe_name(filename)
        size = 0
        with path.open("wb") as fh:
            async for chunk in resp.aiter_bytes():
                fh.write(chunk)
                size += len(chunk)

    result: dict[str, Any] = {"path": str(path), "size": size, "content_type": ctype}
    if path.suffix.lower() == ".pdf" or "pdf" in ctype:
        try:
            result["pages"], text = await asyncio.to_thread(_pdf_text, path)
            result["truncated"] = len(text) > MAX_PDF_CHARS
            result["text"] = text[:MAX_PDF_CHARS]
        except Exception as e:  # noqa: BLE001 - report extraction problems, keep the download
            result["text_error"] = f"No se pudo extraer texto: {e}"
    return result


def _pdf_text(path: Path) -> tuple[int, str]:
    reader = PdfReader(path)
    parts = []
    total = 0
    for i, page in enumerate(reader.pages, 1):
        t = page.extract_text() or ""
        parts.append(f"--- página {i} ---\n{t}")
        total += len(t)
        if total > MAX_PDF_CHARS:
            break
    return len(reader.pages), "\n".join(parts)


# ---------------------------------------------------------------- layer 2: generic API access

_READONLY = re.compile(r"_(get|list|search|check|view|is|can|count|retrieve)(_|$)|_get[a-z]")


@mcp.tool()
async def list_api_functions(filter: str = "", refresh: bool = False) -> dict:
    """Funciones de la API de Moodle habilitadas para tu token (filtra por subcadena)."""
    info = await moodle.site_info(refresh=refresh)
    names = sorted(f["name"] for f in info.get("functions", []))
    total = len(names)
    if filter:
        names = [n for n in names if filter.lower() in n.lower()]
    return {"total_enabled": total, "matching": len(names), "functions": names}


@mcp.tool()
async def probe_api_function(function: str) -> dict:
    """Comprueba si una función está habilitada y qué parámetros obligatorios pide.

    Solo llama de verdad (sin parámetros) a funciones de lectura (get/list/search/view…);
    Moodle responde con el primer parámetro que falta. Repite añadiendo parámetros con call_api.
    """
    info = await moodle.site_info()
    enabled = any(f["name"] == function for f in info.get("functions", []))
    if not enabled:
        similar = [f["name"] for f in info.get("functions", []) if function.split("_")[0] in f["name"]][:20]
        return {"function": function, "enabled": False, "similar": similar}
    if not _READONLY.search(function):
        return {"function": function, "enabled": True,
                "probed": False, "note": "Parece una función de escritura; no se prueba automáticamente."}
    try:
        result = await moodle.call(function, {})
        preview = json.dumps(result, ensure_ascii=False, default=str)
        return {"function": function, "enabled": True, "probed": True,
                "needs_params": False, "result_preview": preview[:2000]}
    except MoodleError as e:
        return {"function": function, "enabled": True, "probed": True,
                "needs_params": True, "error": e.errorcode, "message": str(e)}


@mcp.tool()
async def call_api(function: str, params: dict[str, Any] | None = None, use_cache: bool = False,
                   strip_html: bool = False) -> Any:
    """Llama a cualquier función habilitada de Moodle Web Services.

    params: dict anidado normal; listas y dicts se aplanan al formato de Moodle
    (p. ej. {"courseids": [1, 2]} → courseids[0]=1&courseids[1]=2).
    use_cache: usa la caché en disco (TTL MOODLE_CACHE_TTL).
    strip_html: limpia el HTML de todos los campos de texto.
    Las funciones de escritura actúan sobre tu cuenta real: confírmalo con el usuario antes.
    """
    result = await moodle.call(function, params or {}, cache=use_cache)
    if strip_html:
        result = _strip_all(result)
    text = json.dumps(result, ensure_ascii=False, default=str)
    if len(text) > MAX_RESPONSE_CHARS:
        return {"truncated": True, "total_chars": len(text), "json": text[:MAX_RESPONSE_CHARS]}
    return result


def _strip_all(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip_all(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_all(v) for v in value]
    if isinstance(value, str) and "<" in value and ">" in value:
        return clean_html(value)
    return value


if __name__ == "__main__":
    mcp.run()
