"""One-time setup of the throwaway test qBittorrent instances.

Run inside WSL after `docker compose up -d`:
    python testenv/bootstrap.py

For each instance it:
  * logs in with the password in testenv/.env, or else reads the temporary
    password from `docker logs` and replaces it with a random one saved to .env;
  * applies isolation prefs (no DHT/PeX/LSD/UPnP, queueing off) so the test
    instances only ever talk to each other.
Safe to run again.
"""

from __future__ import annotations

import re
import secrets
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "tests" / "integration"))

from harness import ENV_FILE, INSTANCES, ISOLATION_PREFS, load_env, try_client  # noqa: E402


def temp_password(container: str) -> str | None:
    logs = subprocess.run(["docker", "logs", container], capture_output=True, text=True, check=True)
    found = re.findall(r"temporary password is provided for this session: (\S+)", logs.stdout + logs.stderr)
    return found[-1] if found else None


def set_env_value(key: str, value: str) -> None:
    text = ENV_FILE.read_text() if ENV_FILE.exists() else ""
    line = f"{key}={value}"
    if re.search(rf"^{re.escape(key)}=.*$", text, flags=re.M):
        text = re.sub(rf"^{re.escape(key)}=.*$", line, text, flags=re.M)
    else:
        text = text.rstrip("\n") + ("\n" if text else "") + line + "\n"
    ENV_FILE.write_text(text)


def main() -> int:
    env = load_env()
    for inst in INSTANCES:
        url = env.get(inst.url_key, inst.default_url)
        set_env_value(inst.url_key, url)
        client = try_client(url, env.get(inst.password_key, ""))
        if client is None:
            tmp = temp_password(inst.container)
            client = try_client(url, tmp or "")
            if client is None:
                print(f"{inst.container}: cannot log in with .env or temporary password", file=sys.stderr)
                return 1
            new = secrets.token_urlsafe(18)
            client.app_set_preferences(prefs={"web_ui_password": new})
            set_env_value(inst.password_key, new)
            client = try_client(url, new)
            assert client is not None
            print(f"{inst.container}: password set and saved to {ENV_FILE.name}")
        client.app_set_preferences(prefs={**ISOLATION_PREFS, **inst.extra_prefs})
        print(f"{inst.container}: qBittorrent {client.app_version()} at {url}, isolation prefs applied")
    return 0


if __name__ == "__main__":
    sys.exit(main())
