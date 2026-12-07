# Checks two fixes with real Docker builds:
# 1. a Vite single-page app answers /login and other app paths with its index.html, not a 404
# 2. a Next.js app gets its NEXT_PUBLIC_ variables at build time (before, only VITE_ ones went in)
# Uses placeholder API settings: nothing here talks to a real Vibe Deploy API.
import os
import subprocess
import tempfile
import urllib.error
import urllib.request
import zipfile

os.environ.setdefault("API_URL", "http://127.0.0.1:9")      # nothing listens there: any API call fails fast
os.environ.setdefault("WORKER_TOKEN", "test-only")

import worker
from vibe_agent.builder.builder import remove_container, unpack_upload
from vibe_agent.connect import CADDYFILE, add_api_proxy
from vibe_agent.generator.render import SPA_CADDYFILE, write_caddyfile_line
from vibe_agent.inspector.inspector import inspect

results = []
containers = []
images = []


def check(name, got, want):
    ok = got == want
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name, "->", got)


class FakeProgress:
    def set_stage(self, stage):
        pass

    def log(self, text, level=None):
        pass

    def flush(self):
        pass


def make_zip(files: dict[str, str]) -> str:
    path = tempfile.mktemp(suffix=".zip")
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return path


def deploy(files: dict[str, str], tag: str, env: dict[str, str]) -> dict:
    path = make_zip(files)
    manifest = inspect(path)[0]
    unpacked = unpack_upload(path)
    result = worker.deploy_one_app(unpacked, manifest, tag, dict(env), lambda text: None, FakeProgress())
    images.append(tag)
    if result.get("container_id"):
        containers.append(result["container_id"])
    if not result["success"]:
        print("   deploy failed:", result.get("reason"), "\n", result.get("logs", "")[-1500:])
    return result


def get(url: str) -> tuple[int, str]:
    # React puts <!-- --> between joined text pieces ("greeting:<!-- -->hello"), so drop those
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read().decode(errors="replace").replace("<!-- -->", "")
    except urllib.error.HTTPError as error:
        return error.code, ""


try:
    # ---------- the Caddyfiles are valid ----------
    print("--- Caddy accepts both configs")
    for label, lines in [("single-page app", SPA_CADDYFILE), ("app + /api proxy", CADDYFILE)]:
        dockerfile = "FROM caddy:2-alpine\n" + write_caddyfile_line(lines)
        build = subprocess.run(["docker", "build", "-q", "-t", "vibe-caddy-check:1", "-"], input=dockerfile, capture_output=True, text=True)
        images.append("vibe-caddy-check:1")
        valid = subprocess.run(
            ["docker", "run", "--rm", "-e", "VIBE_API_UPSTREAM=localhost:1", "vibe-caddy-check:1",
             "caddy", "validate", "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile"],
            capture_output=True, text=True,
        )
        check(label + " Caddyfile is valid", build.returncode == 0 and valid.returncode == 0, True)
    check("the /api proxy is still added for connected apps", "reverse_proxy" in add_api_proxy("FROM caddy:2-alpine\n"), True)

    # ---------- 1. Vite single-page app ----------
    print("--- Vite app: refreshing an app path")
    vite_files = {
        "package.json": '{"name": "spa", "private": true, "type": "module", "scripts": {"build": "vite build"}, "devDependencies": {"vite": "6.3.5"}}',
        "index.html": '<!doctype html><html><body><div id="app"></div><script type="module" src="/main.js"></script></body></html>',
        "main.js": 'document.getElementById("app").textContent = "path " + location.pathname + " greeting " + import.meta.env.VITE_GREETING;',
    }
    vite = deploy(vite_files, "vibe-spa-check:1", {"VITE_GREETING": "hello-vite", "SERVER_SECRET": "not-for-the-browser"})
    check("Vite app deployed", vite["success"], True)
    if vite["success"]:
        base = vite["url"].rstrip("/")
        home_status, home = get(base + "/")
        check("/ -> 200", home_status, 200)
        for path in ["/login", "/dashboard/settings", "/projects/12?tab=logs"]:
            status, body = get(base + path)
            check(path + " -> 200 with the app's index.html", (status, '<div id="app">' in body), (200, True))
        script = home.split('src="')[1].split('"')[0]
        status, js = get(base + script)
        check("the JS file itself is served", status == 200 and "greeting" in js, True)
        check("VITE_ value is in the browser code", "hello-vite" in js, True)
        check("server-only value is NOT in the browser code", "not-for-the-browser" in js, False)

    # ---------- 2. Next.js NEXT_PUBLIC_ ----------
    print("--- Next.js app: NEXT_PUBLIC_ at build time (takes a minute or two)")
    next_files = {
        "package.json": '{"name": "nx", "private": true, "scripts": {"build": "next build", "start": "next start"}, '
                        '"dependencies": {"next": "15.3.3", "react": "19.1.0", "react-dom": "19.1.0"}}',
        "pages/index.js": "export default function Home() { return <p>greeting:{process.env.NEXT_PUBLIC_GREETING}:end</p>; }\n",
    }
    env = {"NEXT_PUBLIC_GREETING": "hello-next", "SERVER_SECRET": "not-for-the-browser"}

    nextjs = deploy(next_files, "vibe-next-check:1", env)
    check("Next.js app deployed", nextjs["success"], True)
    if nextjs["success"]:
        status, page = get(nextjs["url"].rstrip("/") + "/")
        check("NEXT_PUBLIC_ value is in the built page", (status, "greeting:hello-next:end" in page), (200, True))
        check("server-only value is NOT in the page", "not-for-the-browser" in page, False)

    # the old behaviour, to show what was broken: only VITE_ names went into the build
    worker.BROWSER_PREFIXES = ("VITE_",)
    old = deploy(next_files, "vibe-next-old:1", env)
    worker.BROWSER_PREFIXES = ("VITE_", "NEXT_PUBLIC_")
    if old["success"]:
        status, page = get(old["url"].rstrip("/") + "/")
        check("before the fix, the value was missing (shows the bug)", "greeting::end" in page, True)
finally:
    for container_id in containers:
        remove_container(container_id)
    for tag in set(images):
        subprocess.run(["docker", "rmi", "-f", tag], capture_output=True)

print(f"\n{sum(results)}/{len(results)} passed")
