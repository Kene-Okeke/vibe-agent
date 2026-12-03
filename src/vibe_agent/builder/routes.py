# gives a running app its public address, https://<subdomain>.<our domain>, by telling Caddy where it lives.
# One small file per address in the apps folder, which the server's Caddyfile imports.
# Only on the server: without PUBLIC_DOMAIN and CADDY_APPS_FOLDER set, nothing happens and apps keep their local address
import os
import re
import subprocess

SUBDOMAIN = r"[a-z0-9][a-z0-9-]{0,62}"     # what the backend gives us. Anything else never reaches Caddy's config
ADDRESS = r"127\.0\.0\.1:[0-9]{1,5}"        # where Docker opened the app's port
CADDYFILE = "/etc/caddy/Caddyfile"
RELOAD_TIMEOUT_SECONDS = 60


def is_configured() -> bool:
    return bool(os.getenv("PUBLIC_DOMAIN")) and bool(os.getenv("CADDY_APPS_FOLDER"))


def route_text(subdomain: str, domain: str, address: str) -> str:
    name = "app_" + subdomain.replace("-", "_")
    return ("@" + name + " host " + subdomain + "." + domain + "\n"
            + "handle @" + name + " {\n"
            + "\treverse_proxy " + address + "\n"
            + "}\n")


def reload_caddy() -> str | None:
    # None when Caddy took the new config. A failed reload leaves Caddy on its old config
    try:
        result = subprocess.run(["caddy", "reload", "--config", CADDYFILE], capture_output=True, text=True,
                                timeout=RELOAD_TIMEOUT_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as error:
        return str(error)
    if result.returncode != 0:
        return (result.stderr.strip() or result.stdout.strip() or "caddy reload failed")[-300:]
    return None


def publish(subdomain: str, url: str) -> dict:
    # {"url": the public address, or None, "error": why not, or None}
    if not is_configured():
        return {"url": None, "error": None}
    domain = os.environ["PUBLIC_DOMAIN"]
    address = url.removeprefix("http://")
    if not re.fullmatch(SUBDOMAIN, subdomain or "") or "--" in subdomain[:4] or not re.fullmatch(ADDRESS, address):
        return {"url": None, "error": "unusable subdomain or address: " + repr(subdomain) + " " + repr(address)}

    path = os.path.join(os.environ["CADDY_APPS_FOLDER"], subdomain + ".caddy")
    old_text = None
    if os.path.exists(path):
        with open(path) as file:
            old_text = file.read()
    temporary = path + ".tmp"
    with open(temporary, "w") as file:
        file.write(route_text(subdomain, domain, address))
    os.replace(temporary, path)          # Caddy never reads a half-written file

    error = reload_caddy()
    if error is not None:
        # put back what was there, so the next reload (for any app) still works
        if old_text is None:
            os.remove(path)
        else:
            with open(path, "w") as file:
                file.write(old_text)
        reload_caddy()
        return {"url": None, "error": error}
    return {"url": "https://" + subdomain + "." + domain, "error": None}
