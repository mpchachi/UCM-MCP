"""Daily e-mail digest for the UCM Campus Virtual: deadlines, grades, notices, new material and GPA goal.

Usage:
    uv run daily_digest.py --dry-run     # build the digest, save it to data/last_digest.html, don't send
    uv run daily_digest.py               # build and send it by e-mail (SMTP settings in .env)
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import traceback
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

from pypdf import PdfReader

import server
from moodle import PROJECT_DIR, MoodleError

DATA_DIR = PROJECT_DIR / "data"
STATE_FILE = DATA_DIR / "state.json"
CALENDAR_FILE = DATA_DIR / "eval_calendar.json"
LAST_HTML = DATA_DIR / "last_digest.html"

GOAL = float(os.getenv("GPA_GOAL", "7"))
CERT_PDF = Path(os.path.expanduser(os.getenv("CERTIFICADO_PDF", "~/ucm-campus/certificado.pdf")))
HORIZON_DAYS = 14

m = server.moodle


# ---------------------------------------------------------------- GPA from the transcript


def gpa_status() -> dict:
    text = "\n".join(p.extract_text() or "" for p in PdfReader(CERT_PDF).pages)
    rx = re.compile(r"^\s*(\d{6})\s+(.+?)\s+(\d+(?:,\d+)?)\s+(\d{4}-\d{2})\s+(\S+)\s+(AP|NT|SB|MH)\s+(\d+,\d+)", re.M)
    rows = [(name, float(cr.replace(",", ".")), float(g.replace(",", ".")))
            for _code, name, cr, _y, _c, _q, g in rx.findall(text)]
    credits = sum(r[1] for r in rows)
    points = sum(r[1] * r[2] for r in rows)
    tot = re.search(r"TOTALES\s+([\d,]+)\s+([\d,]+)\s+([\d,]+)", text)
    required = float(tot.group(1).replace(",", ".")) if tot else 381.0
    remaining = required - credits
    return {
        "subjects": len(rows),
        "credits": credits,
        "required": required,
        "remaining": remaining,
        "gpa": points / credits if credits else 0.0,
        "needed": (GOAL * required - points) / remaining if remaining else None,
        "cert_date": datetime.fromtimestamp(CERT_PDF.stat().st_mtime).strftime("%d/%m/%Y"),
    }


# ---------------------------------------------------------------- Moodle data


async def collect() -> dict:
    courses = await server.list_courses(only_current=True, refresh=True)
    names = {c["id"]: c["name"] for c in courses}
    ids = list(names)
    now = int(time.time())

    deadlines = await server.get_upcoming_deadlines(days=HORIZON_DAYS)

    assigns = await server.get_assignments(include_status=True, refresh=True)
    overdue = []
    for a in assigns:
        st = a.get("status", {})
        due = _parse_ts(a.get("due"))
        if (due and now - 14 * 86400 < due < now and st.get("submission") != "submitted"
                and st.get("grading") != "graded"):
            overdue.append(a)

    grades = {}
    for cid in ids:
        try:
            g = await server.get_grades(cid, refresh=True)
        except MoodleError:
            continue
        grades[cid] = [i for i in g["items"] if i["grade"] not in (None, "-", "")]

    forums = await m.call("mod_forum_get_forums_by_courses", {"courseids": ids})
    notices = []
    for f in forums:
        if f.get("type") != "news":
            continue
        for d in await server.get_forum_posts(f["id"], per_page=5, full_message=True):
            notices.append({**d, "course": names.get(f["course"], "?"), "course_id": f["course"]})

    modules = {}
    for cid in ids:
        for s in await server.get_course_contents(cid, refresh=True):
            for mod in s["modules"]:
                if mod["type"] not in ("label", "forum"):
                    modules[str(mod["cmid"])] = {"course": names[cid], "name": mod["name"],
                                                 "type": mod["type"], "url": mod["url"]}

    return {"courses": names, "deadlines": deadlines, "overdue": overdue,
            "grades": grades, "notices": notices, "modules": modules}


def _parse_ts(s: str | None) -> int | None:
    if not s:
        return None
    return int(datetime.strptime(s.split(" ", 1)[1], "%d/%m/%Y %H:%M").timestamp())


# ---------------------------------------------------------------- diff against previous run


def diff(data: dict, state: dict) -> dict:
    first_run = not state
    seen_grades = state.get("grades", {})
    new_grades = []
    for cid, items in data["grades"].items():
        for it in items:
            key = f"{cid}:{it['item']}"
            if first_run or seen_grades.get(key) != it["grade"]:
                new_grades.append({**it, "course": data["courses"][cid], "_new": not first_run})
    seen_notices = set(state.get("notices", []))
    cutoff = time.time() - 3 * 86400
    new_notices = [n for n in data["notices"]
                   if (n["discussion_id"] not in seen_notices) and
                   (not first_run or (_parse_ts(n["modified"]) or 0) > cutoff)]
    seen_mods = set(state.get("modules", []))
    new_mods = [] if first_run else [v for k, v in data["modules"].items() if k not in seen_mods]

    new_state = {
        "grades": {f"{cid}:{it['item']}": it["grade"] for cid, items in data["grades"].items() for it in items},
        "notices": sorted({n["discussion_id"] for n in data["notices"]} | seen_notices),
        "modules": sorted(data["modules"]),
        "last_run": datetime.now().isoformat(timespec="seconds"),
    }
    return {"first_run": first_run, "grades": new_grades, "notices": new_notices,
            "modules": new_mods, "state": new_state}


# ---------------------------------------------------------------- calendar of non-Moodle evaluations


def calendar_events(today: date) -> list[dict]:
    try:
        events = json.loads(CALENDAR_FILE.read_text())["events"]
    except (OSError, KeyError, json.JSONDecodeError):
        return []
    out = []
    for e in events:
        start = date.fromisoformat(e["date"])
        end = date.fromisoformat(e.get("end", e["date"]))
        if end >= today and start <= today + timedelta(days=HORIZON_DAYS):
            out.append({**e, "_start": start, "_end": end})
    return sorted(out, key=lambda e: e["_start"])


# ---------------------------------------------------------------- rendering

ESC = html.escape


def short(course: str) -> str:
    """'REDES Y SEGURIDAD I Grupo C (Clases ...)' -> 'Redes y Seguridad I'."""
    name = re.split(r"\s+(?:-\s*)?Grupo\b|\s+\(|\s+_|,\s*curso", course or "", maxsplit=1)[0].strip()
    small = {"y", "de", "del", "la", "las", "los", "e", "a", "en"}
    words = name.lower().split()
    titled = [w if (i and w in small) else (w.upper() if re.fullmatch(r"[ivx]+", w) else w.capitalize())
              for i, w in enumerate(words)]
    return " ".join(titled)


def num(x: float, nd: int = 2) -> str:
    return f"{x:.{nd}f}".replace(".", ",")


WD = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


def when_badge(day: date, today: date) -> str:
    delta = (day - today).days
    if delta < 0:
        label, color = "en curso", "#B54708"
    elif delta == 0:
        label, color = "HOY", "#B42318"
    elif delta == 1:
        label, color = "mañana", "#C4320A"
    elif delta <= 3:
        label, color = f"en {delta} días", "#B54708"
    else:
        label, color = f"en {delta} días", "#475467"
    return (f'<span style="background:{color};color:#fff;border-radius:4px;padding:1px 6px;'
            f'font-size:11px;font-weight:bold">{label}</span>')


def render(gpa: dict | None, data: dict | None, changes: dict | None, error: str | None) -> tuple[str, str]:
    today = date.today()
    parts: list[str] = []
    urgent_count = 0

    def section(title: str, body: str) -> None:
        parts.append(f'<h2 style="font-size:16px;color:#1F3A5F;border-bottom:2px solid #1F3A5F;'
                     f'padding-bottom:3px;margin:22px 0 8px">{title}</h2>{body}')

    def table(rows: list[list[str]], head: list[str]) -> str:
        th = "".join(f'<th style="text-align:left;padding:5px 8px;background:#F2F5F9;font-size:12px">{h}</th>' for h in head)
        trs = "".join("<tr>" + "".join(f'<td style="padding:5px 8px;border-top:1px solid #E4E7EC;'
                                        f'font-size:13px;vertical-align:top">{c}</td>' for c in r) + "</tr>"
                      for r in rows)
        return f'<table style="border-collapse:collapse;width:100%">{th and "<tr>" + th + "</tr>"}{trs}</table>'

    if error:
        parts.append(f'<div style="background:#FEF3F2;border:1px solid #FDA29B;padding:10px;border-radius:6px">'
                     f'<b>⚠️ No he podido leer el Campus Virtual.</b><br>{ESC(error)}<br>'
                     f'Si el token ha caducado: <code>cd ~/ucm-campus-mcp && uv run get_token.py</code></div>')

    # GPA goal
    if gpa:
        needed = gpa["needed"]
        pct = min(100, max(0, gpa["credits"] / gpa["required"] * 100))
        section("🎯 Objetivo: media de 7 al terminar", (
            f'<p style="margin:4px 0">Media actual <b>{num(gpa["gpa"])}</b> · {gpa["credits"]:.0f} de '
            f'{gpa["required"]:.0f} créditos ({pct:.0f} %).<br>'
            f'Para acabar con un <b>{GOAL:g}</b> necesitas <b style="color:#B42318">{num(needed)} de media</b> en los '
            f'{gpa["remaining"]:.0f} créditos que quedan, es decir, <b>un {num(needed, 1)} o más en cada asignatura</b>.</p>'
            f'<div style="background:#E4E7EC;border-radius:4px;height:8px;width:100%">'
            f'<div style="background:#1F3A5F;border-radius:4px;height:8px;width:{pct:.0f}%"></div></div>'
            f'<p style="font-size:11px;color:#667085;margin:4px 0">Expediente leído de certificado.pdf '
            f'({gpa["cert_date"]}). Cuando salgan notas oficiales, sustituye ese PDF y esto se recalcula.</p>'))

    if data:
        # Deadlines + calendar
        items = []
        for d in data["deadlines"]:
            ts = _parse_ts(d["when"])
            if ts and ts < time.time():
                continue  # already past: shown in the overdue section
            day = date.fromtimestamp(ts) if ts else today
            items.append((day, d["when"].split(" ", 1)[1], d["course"], d["name"].removeprefix("Vencimiento de "),
                          "Campus" + "", d.get("url")))
        for e in calendar_events(today):
            rng = (f'{e["_start"]:%d/%m}' + (f'–{e["_end"]:%d/%m}' if e["_end"] != e["_start"] else ""))
            day = max(e["_start"], today) if e["_start"] <= today <= e["_end"] else e["_start"]
            items.append((day, rng, e["course"], e["what"], "Guía docente", None))
        items.sort(key=lambda x: (x[0], x[1]))
        urgent = [i for i in items if (i[0] - today).days <= 1]
        later = [i for i in items if (i[0] - today).days > 1]
        urgent_count = len(urgent)

        def rows(lst):
            out = []
            for day, when, course, what, src, url in lst:
                w = f'<a href="{ESC(url)}">{ESC(what)}</a>' if url else ESC(what)
                out.append([f"{when_badge(day, today)}<br><span style='font-size:11px;color:#667085'>"
                            f"{WD[day.weekday()]} {ESC(when)}</span>", ESC(short(course)), w,
                            f"<span style='font-size:11px;color:#667085'>{src}</span>"])
            return out

        section("🔥 Hoy y mañana", table(rows(urgent), ["Cuándo", "Asignatura", "Qué", "Fuente"])
                if urgent else "<p>Nada para hoy ni mañana. Buen día para adelantar trabajo. 💪</p>")
        section(f"📅 Próximos {HORIZON_DAYS} días", table(rows(later), ["Cuándo", "Asignatura", "Qué", "Fuente"])
                if later else "<p>Sin entregas ni pruebas en el horizonte.</p>")

        if data["overdue"]:
            section("⚠️ Vencidas sin entregar (últimos 14 días)", table(
                [[ESC(a["due"]), ESC(short(a["course"])), ESC(a["name"]),
                  "aún puedes entregar" if a["status"].get("can_edit") else "cerrada"] for a in data["overdue"]],
                ["Venció", "Asignatura", "Tarea", "Estado"]))

    if changes:
        if changes["grades"]:
            title = "📊 Notas publicadas en el campus" if changes["first_run"] else "🆕 Notas nuevas o cambiadas"
            section(title, table(
                [[ESC(short(g["course"])), ESC(g["item"] or ""), f'<b>{ESC(g["grade"])}</b>',
                  ESC(html.unescape(g.get("range") or "")), ESC((g.get("feedback") or "")[:200])] for g in changes["grades"]],
                ["Asignatura", "Elemento", "Nota", "Rango", "Comentario"]))
        if changes["notices"]:
            section("📣 Avisos nuevos", "".join(
                f'<div style="margin:6px 0;padding:8px;background:#F9FAFB;border-left:3px solid #1F3A5F">'
                f'<b>{ESC(short(n["course"]))}</b>: {ESC(n["subject"])}<br>'
                f'<span style="font-size:11px;color:#667085">{ESC(n["author"] or "")} · {ESC(n["modified"] or "")}</span>'
                f'<p style="margin:4px 0;font-size:13px;white-space:pre-wrap">{ESC(n["message"][:700])}'
                f'{"…" if len(n["message"]) > 700 else ""}</p></div>' for n in changes["notices"]))
        if changes["modules"]:
            section("📁 Material nuevo", table(
                [[ESC(short(x["course"])), f'<a href="{ESC(x["url"] or "")}">{ESC(x["name"])}</a>', ESC(x["type"])]
                 for x in changes["modules"]], ["Asignatura", "Recurso", "Tipo"]))
        if changes["first_run"]:
            parts.append('<p style="font-size:12px;color:#667085">Primer resumen: a partir de mañana solo verás '
                         'lo nuevo (notas, avisos y material).</p>')

    head = (f'<div style="font-family:-apple-system,Segoe UI,Helvetica,Arial,sans-serif;max-width:760px;'
            f'margin:auto;color:#101828"><h1 style="font-size:20px;margin:0">Campus UCM · '
            f'{WD[today.weekday()]} {today:%d/%m/%Y}</h1>'
            f'<p style="color:#667085;margin:2px 0 0">Resumen diario de entregas, notas y avisos</p>')
    body = head + "".join(parts) + (
        f'<p style="font-size:11px;color:#98A2B3;margin-top:24px">Generado {datetime.now():%d/%m/%Y %H:%M} '
        f'por ~/ucm-campus-mcp/daily_digest.py</p></div>')
    subject = f"📚 Campus {today:%d/%m}" + (f" · {urgent_count} para hoy/mañana" if urgent_count else "")
    if error:
        subject += " · ⚠️ error de acceso"
    return subject, body


def html_to_text(body: str) -> str:
    text = re.sub(r"<(br|/p|/tr|/h[12]|/div)[^>]*>", "\n", body)
    text = re.sub(r"</t[dh]>", " | ", text)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def send(subject: str, body: str) -> None:
    host = os.getenv("SMTP_HOST", "smtp.gmail.com")
    port = int(os.getenv("SMTP_PORT", "465"))
    user = os.environ["SMTP_USER"]
    password = os.environ["SMTP_PASSWORD"]
    to = os.environ["DIGEST_TO"]
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = os.getenv("SMTP_FROM", user)
    msg["To"] = to
    msg.set_content(html_to_text(body))
    msg.add_alternative(body, subtype="html")
    with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context()) as s:
        s.login(user, password)
        s.send_message(msg)


# ---------------------------------------------------------------- main


async def build() -> tuple[str, str, dict | None]:
    gpa = data = changes = None
    error = None
    try:
        gpa = gpa_status()
    except Exception as e:  # noqa: BLE001 - the digest should still go out
        error = f"No pude leer el expediente ({CERT_PDF}): {e}"
    try:
        data = await collect()
        state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
        changes = diff(data, state)
    except Exception as e:  # noqa: BLE001
        traceback.print_exc()
        error = (error + " · " if error else "") + str(e)
    finally:
        await m.aclose()
    subject, body = render(gpa, data, changes, error)
    return subject, body, changes["state"] if changes else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="no enviar ni guardar el estado")
    parser.add_argument("--set-password", action="store_true", help="guardar la contraseña de aplicación SMTP en .env")
    args = parser.parse_args()

    if args.set_password:
        from getpass import getpass
        from dotenv import set_key
        from moodle import ENV_FILE
        pw = getpass(f"Contraseña de aplicación para {os.getenv('SMTP_USER')} (no se muestra): ").replace(" ", "")
        set_key(str(ENV_FILE), "SMTP_PASSWORD", pw, quote_mode="never")
        os.chmod(ENV_FILE, 0o600)
        print("Guardada en .env")
        return 0

    DATA_DIR.mkdir(exist_ok=True)
    subject, body, new_state = asyncio.run(build())
    LAST_HTML.write_text(body)
    print(subject)
    if args.dry_run:
        print(f"(dry-run) HTML en {LAST_HTML}")
        return 0
    send(subject, body)
    if new_state:
        STATE_FILE.write_text(json.dumps(new_state, ensure_ascii=False, indent=1))
    print(f"Enviado a {os.environ['DIGEST_TO']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
