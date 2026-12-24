# Checks a Node server written with Node's own http module (no Express or similar) gets a plan from the rules,
# without asking the LLM. Before, its framework came out "unknown", so a busy LLM failed the deploy.
# Then builds and runs one with real Docker: server.js + package.json with no dependencies, + a public/ folder
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

from vibe_agent.generator.planner import detect_framework, make_build_plan, node_file_in
from vibe_agent.generator.render import render_dockerfile
from vibe_agent.inspector.inspector import inspect
from vibe_agent.manifest import Manifest

results = []


def check(name, got, want):
    ok = got == want
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name, "->", got)


def manifest(package: dict, files: list[str], lockfile: str | None = None, app_type: str = "node") -> Manifest:
    marker_files = {"package.json": json.dumps(package)}
    return Manifest(folder=".", markers=list(marker_files), marker_files=marker_files,
                    files=["package.json"] + files, lockfile=lockfile, app_type=app_type)


# 1. reading the file out of a start command
check("node server.js", node_file_in("node server.js"), "server.js")
check("node ./src/main.js", node_file_in("node ./src/main.js"), "src/main.js")
check("flags are skipped", node_file_in("node --enable-source-maps dist/index.js"), "dist/index.js")
check("not node", node_file_in("react-scripts start"), None)
check("empty", node_file_in(""), None)

# 2. plans
PLAIN = {"name": "game-server", "type": "commonjs", "scripts": {"start": "node server.js"}}
plan = make_build_plan(manifest(PLAIN, ["server.js", "public/index.html", "public/admin.html", "README.md"]))
check("start: node server.js, no packages -> Node server", plan.framework, "node-server")
check("... starts with its start script", plan.start_command, "npm run start")
check("... no build step", plan.build_command, None)
check("... listens on 3000 (PORT is set to it)", plan.port, 3000)
check("... runs on Node 22", plan.runtime_version, "22")

plan = make_build_plan(manifest({"scripts": {"start": "node src/main.js"}}, ["src/main.js"]))
check("start runs a file in a folder", (plan.framework, plan.start_command), ("node-server", "npm run start"))

plan = make_build_plan(manifest({"scripts": {"start": "node server"}}, ["server.js"]))
check("start without .js", plan.framework, "node-server")

built = {"scripts": {"build": "tsc", "start": "node dist/index.js"}, "devDependencies": {"typescript": "^5"}}
plan = make_build_plan(manifest(built, ["src/index.ts", "tsconfig.json"]))
check("TypeScript: start file is made by the build", (plan.framework, plan.build_command), ("node-server", "npm run build"))

plan = make_build_plan(manifest({"name": "x"}, ["server.js"]))
check("no scripts, server.js -> Node server", (plan.framework, plan.start_command), ("node-server", "node server.js"))
plan = make_build_plan(manifest({"name": "x"}, ["index.js"]))
check("no scripts, index.js -> Node server", (plan.framework, plan.start_command), ("node-server", "node index.js"))

# 3. things that must NOT become a plain Node server (the rule only: the LLM isn't called in tests)
check("start names a file that isn't there -> still unknown",
      detect_framework(manifest({"scripts": {"start": "node missing.js"}}, ["server.js"])), "unknown")
check("start in watch mode (dev) -> still unknown",
      detect_framework(manifest({"scripts": {"start": "node --watch server.js"}}, ["server.js"])), "unknown")
cra = {"scripts": {"start": "react-scripts start", "build": "react-scripts build"},
       "dependencies": {"react": "^18", "react-dom": "^18", "react-scripts": "5.0.1"}}
check("Create React App (has src/index.js) -> not a Node server",
      detect_framework(manifest(cra, ["src/index.js", "public/index.html"])), "unknown")
check("build script but no start -> not guessed",
      detect_framework(manifest({"scripts": {"build": "webpack"}}, ["index.js"])), "unknown")

# 4. named frameworks still win
plan = make_build_plan(manifest({"scripts": {"start": "node server.js"}, "dependencies": {"express": "^4"}}, ["server.js"]))
check("Express app unchanged", (plan.framework, plan.start_command), ("node-server", "npm run start"))
plan = make_build_plan(manifest({"scripts": {"build": "vite build", "start": "node server.js"}, "devDependencies": {"vite": "^6"}},
                                ["server.js", "index.html"]))
check("Vite app with a node start script stays Vite", plan.framework, "vite")
plan = make_build_plan(manifest({"scripts": {"start": "next start", "build": "next build"}, "dependencies": {"next": "15"}}, []))
check("Next.js unchanged", plan.framework, "next")


# 5. the inspector + planner on a real ZIP, then a real Docker build
SERVER = """const http = require('http');
const fs = require('fs');
const path = require('path');
const PORT = parseInt(process.env.PORT || '3000', 10);
const server = http.createServer((req, res) => {
  if (req.url === '/api/ping') { res.writeHead(200, {'Content-Type': 'application/json'}); return res.end('{"ok":true}'); }
  const file = req.url === '/admin' ? 'admin.html' : 'index.html';
  fs.readFile(path.join(__dirname, 'public', file), (err, data) => {
    if (err) { res.writeHead(404); return res.end('not found'); }
    res.writeHead(200, {'Content-Type': 'text/html; charset=utf-8'}); res.end(data);
  });
});
server.listen(PORT, () => console.log('started on ' + PORT));
"""


def make_zip() -> str:
    path = tempfile.mktemp(suffix=".zip")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("package.json", json.dumps(PLAIN, indent=2))
        archive.writestr("server.js", SERVER)
        archive.writestr("public/index.html", "<!doctype html><title>front</title><h1>front page here</h1>")
        archive.writestr("public/admin.html", "<!doctype html><title>admin</title><h1>admin page here</h1>")
        archive.writestr("README.md", "# a plain Node server\n")
    return path


zip_path = make_zip()
apps = inspect(zip_path)
check("inspector finds one app", len(apps), 1)
plan = make_build_plan(apps[0])
check("real ZIP: Node server from the rules", (plan.framework, plan.start_command, plan.port), ("node-server", "npm run start", 3000))


def docker(*args, **kw):
    return subprocess.run(["docker", *args], capture_output=True, text=True, **kw)


def get(url: str) -> tuple[int, str]:
    for _ in range(40):
        try:
            with urllib.request.urlopen(url, timeout=3) as reply:
                return reply.status, reply.read().decode()
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode()
        except Exception:
            time.sleep(0.5)
    return 0, ""


if docker("info").returncode != 0:
    print("Docker isn't running: skipped the real build")
else:
    print("building the plain Node server...")
    folder = tempfile.mkdtemp()
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(folder)
    with open(os.path.join(folder, "Dockerfile"), "w") as file:
        file.write(render_dockerfile(plan))
    name = "vd-try-plain-node"
    result = docker("build", "-q", "-t", name, folder, timeout=900)
    check("Docker build works", result.returncode, 0)
    if result.returncode != 0:
        print(result.stderr[-2000:])
    else:
        docker("rm", "-f", name)
        docker("run", "-d", "--name", name, "-p", "127.0.0.1:18091:3000", name)
        status, body = get("http://127.0.0.1:18091/")
        check("front page answers", (status, "front page here" in body), (200, True))
        status, body = get("http://127.0.0.1:18091/admin")
        check("second page answers", (status, "admin page here" in body), (200, True))
        status, body = get("http://127.0.0.1:18091/api/ping")
        check("its API answers", (status, body), (200, '{"ok":true}'))
        docker("rm", "-f", name)
        docker("rmi", "-f", name)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
