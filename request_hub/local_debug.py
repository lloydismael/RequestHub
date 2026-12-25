"""Run the single-process F5 server against local PostgreSQL only."""

import os
import subprocess
import sys
from pathlib import Path

from dotenv import dotenv_values

WORKSPACE = Path(__file__).resolve().parents[1]


def configure_local(path: Path) -> None:
    config = dotenv_values(path, encoding="utf-8-sig", interpolate=False)
    required = ("DB_NAME", "DB_USER", "DB_PASSWORD", "DJANGO_SECRET_KEY")
    if config.get("DB_HOST") != "127.0.0.1" or not all(config.get(key) for key in required):
        raise SystemExit("Local: configure .env.local with DB_HOST=127.0.0.1 and local credentials.")
    port = config.get("DB_PORT") or ""
    if not port.isascii() or not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535:
        raise SystemExit("Local: set a valid DB_PORT in .env.local.")
    os.environ.update({key: value for key, value in config.items() if value is not None})
    os.environ.update(
        DJANGO_SETTINGS_MODULE="request_hub.settings", DJANGO_DEBUG="True",
        PYTHON_DOTENV_DISABLED="1", PGHOSTADDR="127.0.0.1",
    )
    os.environ.pop("PGSERVICE", None)


def start_postgres(root: Path) -> None:
    data = root / "data"
    if not (data / "PG_VERSION").is_file() or os.environ["DB_PORT"] != "55432":
        return  # Other installations manage their own server lifecycle.
    ctl = root / "pgsql" / "bin" / "pg_ctl.exe"
    if not ctl.is_file():
        raise SystemExit(f"Local: restore PostgreSQL at {ctl}.")
    command = [str(ctl), "-D", str(data)]
    status = subprocess.run([*command, "status"], stdout=subprocess.DEVNULL)
    if status.returncode == 3:
        log = root / "postgres.log"
        result = subprocess.run([*command, "-l", str(log), "-o", "-h 127.0.0.1 -p 55432", "-w", "start"])
        if result.returncode:
            raise SystemExit(f"Local: PostgreSQL startup failed. Check {log}.")
    elif status.returncode:
        raise SystemExit("Local: cannot determine PostgreSQL status.")


def main() -> None:
    configure_local(WORKSPACE / ".env.local")
    if sys.argv[1:] == ["--start-postgres"]:
        # Keep PostgreSQL outside the debugger's process tree when Stop is pressed.
        if os.name == "nt":
            start_postgres(Path(os.environ["LOCALAPPDATA"]) / "RequestHub" / "postgres")
        return
    sys.path.insert(0, str(WORKSPACE))
    from django.core.management import execute_from_command_line

    execute_from_command_line([str(WORKSPACE / "manage.py"), "runserver", "127.0.0.1:8000", "--noreload"])


if __name__ == "__main__":
    main()
