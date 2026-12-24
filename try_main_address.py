"""The project's own address goes to its one frontend, so the live link opens the app and not the API.
Run: uv run python try_main_address.py"""
import os
import sys
import tempfile
import zipfile

os.environ["API_URL"] = "http://127.0.0.1:1"      # nothing listens here
os.environ["WORKER_TOKEN"] = "test"
import worker

results = []
def check(name, got, want):
    results.append(got == want)
    print(("PASS " if got == want else "FAIL ") + name + ("" if got == want else f"\n     got  {got!r}\n     want {want!r}"))

class Log:
    def __init__(self): self.lines = []
    def set_stage(self, stage): pass
    def log(self, text, level=None): self.lines.append(text)

EXPRESS = {"package.json": '{"dependencies": {"express": "4"}, "scripts": {"start": "node server.js"}}', "server.js": "require('express')().listen(3000)"}
REACT_ROUTER = {"package.json": '{"dependencies": {"react-router": "7", "@react-router/node": "7"}, "devDependencies": {"@react-router/dev": "7", "vite": "6"}, "scripts": {"build": "react-router build", "start": "react-router-serve ./build/server/index.js"}}',
                "react-router.config.ts": "export default { ssr: true }", "app/root.tsx": "export default function App() {}"}
VITE = {"package.json": '{"devDependencies": {"vite": "6"}, "scripts": {"build": "vite build"}}', "index.html": "<html>", "src/main.jsx": "fetch('/x')"}
FASTAPI = {"requirements.txt": "fastapi\nuvicorn", "main.py": "from fastapi import FastAPI\napp = FastAPI()"}

def project(apps, env={}, subdomain="census"):
    # apps: [(folder, files)] in ZIP order. Returns (main position, folders in inspect order, log)
    path = os.path.join(tempfile.mkdtemp(), "a.zip")
    with zipfile.ZipFile(path, "w") as z:
        for folder, files in apps:
            for name, text in files.items(): z.writestr("p/" + folder + "/" + name, text)
    manifests = worker.inspect(path)
    unpacked = worker.unpack_upload(path)
    log = Log()
    main = worker.pick_main(unpacked, manifests, env, subdomain, log)
    return manifests[main].folder, log

def main_of(apps, **kw): return project(apps, **kw)[0]

print("--- who gets the project's address")
check("census: Express backend + React Router (server rendered) frontend -> the frontend",
      main_of([("census-backend", EXPRESS), ("census-frontend", REACT_ROUTER)]), "p/census-frontend/")
check("FastAPI backend + Vite frontend -> the frontend", main_of([("api", FASTAPI), ("web", VITE)]), "p/web/")
check("the frontend comes first anyway -> still the frontend", main_of([("a-web", VITE), ("z-api", FASTAPI)]), "p/a-web/")
check("one app -> that app", main_of([("api", FASTAPI)]), "p/api/")
check("two frontends -> the first app, as before", main_of([("api", FASTAPI), ("web", VITE), ("web2", VITE)]), "p/api/")
check("two backends, no frontend -> the first app, as before", main_of([("api", FASTAPI), ("api2", EXPRESS)]), "p/api/")

print("--- the frontend already uses the project's address to reach the backend")
calls = dict(REACT_ROUTER, **{"app/api.js": "const API = 'https://census.vibedeploy.org/api'"})
folder, log = project([("census-backend", EXPRESS), ("census-frontend", calls)])
check("in its code -> the backend keeps the address", folder, "p/census-backend/")
check("and the page says why", any("Kept your backend" in line for line in log.lines), True)
check("in a variable -> the backend keeps the address",
      main_of([("census-backend", EXPRESS), ("census-frontend", REACT_ROUTER)], env={"VITE_API_URL": "https://CENSUS.vibedeploy.org"}), "p/census-backend/")
check("in its .env file -> the backend keeps the address",
      main_of([("census-backend", EXPRESS), ("census-frontend", dict(REACT_ROUTER, **{".env": "API=https://census.vibedeploy.org"}))]), "p/census-backend/")
check("another project's address doesn't count",
      main_of([("census-backend", EXPRESS), ("census-frontend", dict(REACT_ROUTER, **{"app/api.js": "'https://census2.vibedeploy.org'"}))]), "p/census-frontend/")
check("localhost doesn't count", main_of([("census-backend", EXPRESS), ("census-frontend", dict(REACT_ROUTER, **{"app/api.js": "'http://localhost:3000/api'"}))]), "p/census-frontend/")

print("--- the address it is given")
given = []
worker.publish = lambda name, url: (given.append(name), {"url": "https://" + name + ".example.test", "error": None})[1]
service = {"folder": "p/census-frontend/", "success": True, "url": "http://local", "logs": "", "container_id": "c"}
worker.give_public_address(dict(service), "census", 1, 1, Log())
worker.give_public_address(dict(service), "census", 0, 1, Log())
check("main -> census, the other -> census--1", given, ["census", "census--1"])

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
