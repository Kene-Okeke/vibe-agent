"""Connect a Vite frontend to its backend, when both are in the same ZIP.

The frontend's own web server sends /api/... on to the backend. The browser only ever talks to one
address, so it doesn't matter which port the backend gets, and CORS isn't needed.

We only do this when it's clear: one Vite app, one backend, and one variable that is
always followed by "/api/", like import.meta.env.VITE_API_URL + "/api/login".
That variable is then built as "" so the browser asks for "/api/login".
"""
import os
import re

BACKENDS = {"laravel", "fastapi", "flask", "node-server"}
SOURCE_ENDINGS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".vue", ".svelte")
SKIP_FOLDERS = {"node_modules", "dist", "build", ".git"}

ANY_USE = re.compile(r"import\.meta\.env\.(VITE_\w+)")
API_USES = [
    re.compile(r"import\.meta\.env\.(VITE_\w+)\s*\+\s*[\"'`]/api/"),       # VITE_API_URL + "/api/login"
    re.compile(r"\$\{\s*import\.meta\.env\.(VITE_\w+)\s*\}/api/"),         # `${VITE_API_URL}/api/login`
]

# $VIBE_API_UPSTREAM is the backend's address, given to the container when it starts
CADDYFILE = [
    ":80 {",
    "root * /usr/share/caddy",
    "handle /api/* {",
    "reverse_proxy {$VIBE_API_UPSTREAM}",
    "}",
    "handle {",
    "try_files {path} /index.html",     # NEW: refreshing /login gets the app, not a 404 (see render.SPA_CADDYFILE)
    "file_server",
    "}",
    "}",
]


def find_pair(frameworks: list[str]) -> tuple[int, int] | None:
    # (frontend, backend) positions in the list, only when there's exactly one of each
    if len(frameworks) != 2 or frameworks.count("vite") != 1:
        return None
    frontend = frameworks.index("vite")
    backend = 1 - frontend
    if frameworks[backend] not in BACKENDS:
        return None
    return frontend, backend


def count_uses(app_folder: str) -> tuple[dict[str, int], dict[str, int]]:
    # how often each VITE_ variable is used, and how often it is followed by "/api/"
    total, before_api = {}, {}
    for folder, folders, files in os.walk(app_folder):
        folders[:] = [name for name in folders if name not in SKIP_FOLDERS]
        for name in files:
            if not name.endswith(SOURCE_ENDINGS):
                continue
            with open(os.path.join(folder, name), errors="replace") as file:
                text = file.read()
            for variable in ANY_USE.findall(text):
                total[variable] = total.get(variable, 0) + 1
            for pattern in API_USES:
                for variable in pattern.findall(text):
                    before_api[variable] = before_api.get(variable, 0) + 1
    return total, before_api


def find_api_variable(app_folder: str, env: dict[str, str]) -> tuple[str | None, list[str]]:
    # (the variable to connect, or None when it isn't clear; unset variables that look like an address)
    total, before_api = count_uses(app_folder)
    unset = [name for name in sorted(total) if name not in env and re.search(r"API|_URL$", name)]
    if len(before_api) == 1:
        name = list(before_api)[0]
        # used for something else too (like a "/sanctum" address)? then "" could break that
        if before_api[name] == total[name] and name not in env:
            return name, unset
    return None, unset


def add_api_proxy(dockerfile: str) -> str:
    if "FROM caddy:" not in dockerfile:
        return dockerfile
    lines = " ".join("'" + line + "'" for line in CADDYFILE)
    return dockerfile.rstrip("\n") + "\nRUN printf '%s\\n' " + lines + " > /etc/caddy/Caddyfile\n"
