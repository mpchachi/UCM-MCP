"""Obtain a Moodle web-service token for the UCM Campus Virtual via the mobile-app SSO flow.

Usage:
    uv run get_token.py            # guided capture, saves MOODLE_URL / MOODLE_TOKEN in .env
    uv run get_token.py --check    # verify the saved token (core_webservice_get_site_info)
    uv run get_token.py --no-browser   # print the URL instead of opening it
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
import os
import platform
import random
import re
import sys
import webbrowser
from urllib.parse import unquote

from dotenv import dotenv_values, set_key

from moodle import DEFAULT_URL, ENV_FILE, Moodle, MoodleError


def devtools_hint() -> str:
    system = platform.system()
    if system == "Darwin":
        return "Cmd+Option+I (Chrome/Edge/Firefox) · en Safari activa antes 'Mostrar funciones para desarrolladores web'"
    return "F12 o Ctrl+Shift+I"


def decode_token(raw: str) -> tuple[str, str, str]:
    """Return (signature, token, privatetoken) from a moodlemobile://token=... URL or bare base64."""
    raw = unquote(raw.strip().strip("'\""))
    match = re.search(r"token=([A-Za-z0-9+/=_-]+)", raw)
    b64 = match.group(1) if match else raw
    b64 = b64.replace("-", "+").replace("_", "/")
    b64 += "=" * (-len(b64) % 4)
    try:
        decoded = base64.b64decode(b64, validate=True).decode()
    except (binascii.Error, UnicodeDecodeError) as e:
        raise ValueError(f"No es un base64 válido: {e}") from e
    parts = decoded.split(":::")
    if len(parts) < 2 or not parts[1]:
        raise ValueError(f"Formato inesperado (se esperaba firma:::token:::privatetoken), {len(parts)} campos")
    return parts[0], parts[1], parts[2] if len(parts) > 2 else ""


def capture(moodle_url: str, open_browser: bool) -> None:
    passport = str(random.randint(10**8, 10**9))
    launch = (f"{moodle_url}/admin/tool/mobile/launch.php"
              f"?service=moodle_mobile_app&passport={passport}&urlscheme=moodlemobile")

    print(f"Sistema detectado: {platform.system()} {platform.machine()}\n")
    print("PASO 1 · Abre DevTools ANTES de iniciar sesión, para no perderte la redirección.")
    print(f"         Atajo: {devtools_hint()}  → pestaña Network (marca 'Preserve log') o Console.\n")
    print("PASO 2 · Abre esta URL e inicia sesión con el SSO de la UCM:\n")
    print(f"   {launch}\n")
    if open_browser:
        webbrowser.open(launch)
        print("   (abierta en tu navegador por defecto)\n")
    print("PASO 3 · Al terminar, el navegador intentará abrir 'moodlemobile://token=...'.")
    print("         - Console: verás un error tipo \"Failed to launch 'moodlemobile://token=...'\"")
    print("         - Network: la última petición a launch.php → cabecera 'Location'.")
    print("         Copia la URL completa moodlemobile://token=... (o solo el base64).\n")

    raw = input("Pega aquí la URL y pulsa Enter: ").strip()
    signature, token, _private = decode_token(raw)

    expected = hashlib.md5(f"{moodle_url}{passport}".encode()).hexdigest()
    if signature != expected:
        print("⚠️  La firma no coincide con el passport de esta ejecución "
              "(¿la URL viene de otro intento?). Guardo el token igualmente.")

    ENV_FILE.touch(mode=0o600, exist_ok=True)
    set_key(str(ENV_FILE), "MOODLE_URL", moodle_url, quote_mode="never")
    set_key(str(ENV_FILE), "MOODLE_TOKEN", token, quote_mode="never")
    os.chmod(ENV_FILE, 0o600)
    print(f"\n✅ Token guardado en {ENV_FILE} (permisos 600). Token: {token[:4]}…{token[-4:]}")


async def check(moodle_url: str, token: str | None = None) -> int:
    m = Moodle(url=moodle_url, token=token)
    try:
        info = await m.site_info(refresh=True)
    except MoodleError as e:
        print(f"❌ {e}")
        return 1
    finally:
        await m.aclose()
    print(f"✅ Conectado a {info.get('sitename')} ({info.get('siteurl')})")
    print(f"   Nombre:    {info.get('fullname')}")
    print(f"   Usuario:   {info.get('username')}")
    print(f"   userid:    {info.get('userid')}")
    print(f"   Funciones: {len(info.get('functions', []))} habilitadas")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="solo verificar el token guardado")
    parser.add_argument("--no-browser", action="store_true", help="no abrir el navegador automáticamente")
    parser.add_argument("--url", default=os.getenv("MOODLE_URL", DEFAULT_URL), help="URL base de Moodle")
    args = parser.parse_args()
    moodle_url = args.url.rstrip("/")

    if args.check:
        return asyncio.run(check(moodle_url))

    try:
        capture(moodle_url, open_browser=not args.no_browser)
    except ValueError as e:
        print(f"❌ {e}")
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\nCancelado.")
        return 1
    print("\nVerificando…")
    os.environ.pop("MOODLE_TOKEN", None)
    return asyncio.run(check(moodle_url, dotenv_values(ENV_FILE).get("MOODLE_TOKEN")))


if __name__ == "__main__":
    sys.exit(main())
