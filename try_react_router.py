# Checks React Router v7 (framework mode) and Remix apps get the right plan:
# - server rendering on (the default) -> a Node server started with react-router-serve
# - ssr: false (SPA mode) -> static files from build/client, served by Caddy
# Then builds and runs both with real Docker, from made-up apps that look like the official templates.
# Pass a ZIP path to also plan (and build and run) that real app: python try_react_router.py ~/Downloads/app.zip
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

from vibe_agent.generator.planner import is_react_router, make_build_plan
from vibe_agent.generator.render import render_dockerfile
from vibe_agent.inspector.inspector import inspect
from vibe_agent.manifest import Manifest

results = []


def check(name, got, want):
    ok = got == want
    results.append(ok)
    print(("PASS " if ok else "FAIL ") + name, "->", got)


def manifest(package: dict, files: dict[str, str]) -> Manifest:
    marker_files = {"package.json": json.dumps(package)} | files
    return Manifest(folder=".", markers=list(marker_files), marker_files=marker_files,
                    files=list(marker_files) + ["package-lock.json", "app/root.tsx"],
                    lockfile="package-lock.json", app_type="node")


ROUTER_PACKAGE = {
    "type": "module",
    "scripts": {"build": "react-router build", "dev": "react-router dev",
                "start": "react-router-serve ./build/server/index.js"},
    "dependencies": {"@react-router/node": "^7.7.0", "@react-router/serve": "^7.7.0", "react": "^19.1.0",
                     "react-dom": "^19.1.0", "react-router": "^7.7.0", "isbot": "^5.1.27"},
    "devDependencies": {"@react-router/dev": "^7.7.0", "vite": "^6.3.3"},
}
VITE_CONFIG = 'import { reactRouter } from "@react-router/dev/vite";\nexport default defineConfig({ plugins: [reactRouter()] });\n'
SSR_CONFIG = 'export default {\n  // Server-side render by default, to enable SPA mode set this to `false`\n  ssr: true,\n} satisfies Config;\n'
SPA_CONFIG = 'export default {\n  ssr: false,\n} satisfies Config;\n'

# 1. plans
plan = make_build_plan(manifest(ROUTER_PACKAGE, {"vite.config.ts": VITE_CONFIG, "react-router.config.ts": SSR_CONFIG}))
check("ssr: true is a Node server", plan.framework, "node-server")
check("ssr: true starts with its start script", plan.start_command, "npm run start")
check("ssr: true listens on 3000", plan.port, 3000)
check("ssr: true builds with its build script", plan.build_command, "npm run build")

plan = make_build_plan(manifest(ROUTER_PACKAGE, {"vite.config.ts": VITE_CONFIG}))
check("no react-router.config means server rendering", plan.framework, "node-server")

no_start = dict(ROUTER_PACKAGE, scripts={"build": "react-router build", "dev": "react-router dev"})
plan = make_build_plan(manifest(no_start, {"vite.config.ts": VITE_CONFIG}))
check("no start script: react-router-serve", plan.start_command, "npx react-router-serve ./build/server/index.js")

custom = 'export default { ssr: true, buildDirectory: "out" } satisfies Config;\n'
plan = make_build_plan(manifest(no_start, {"vite.config.ts": VITE_CONFIG, "react-router.config.ts": custom}))
check("buildDirectory is used", plan.start_command, "npx react-router-serve ./out/server/index.js")

plan = make_build_plan(manifest(ROUTER_PACKAGE, {"vite.config.ts": VITE_CONFIG, "react-router.config.ts": SPA_CONFIG}))
check("ssr: false is a static site", plan.framework, "vite")
check("ssr: false ships build/client", plan.output_dir, "build/client")
check("ssr: false is served on 80", plan.port, 80)
check("ssr: false Dockerfile copies build/client", "COPY --from=build /app/build/client /usr/share/caddy" in render_dockerfile(plan), True)

commented = 'export default {\n  // ssr: false,\n  ssr: true,\n} satisfies Config;\n'
plan = make_build_plan(manifest(ROUTER_PACKAGE, {"react-router.config.ts": commented}))
check("ssr: false in a comment doesn't count", plan.framework, "node-server")

remix = {"scripts": {"build": "remix vite:build", "dev": "remix vite:dev"},
         "dependencies": {"@remix-run/node": "^2", "@remix-run/react": "^2", "@remix-run/serve": "^2"},
         "devDependencies": {"@remix-run/dev": "^2", "vite": "^5"}}
plan = make_build_plan(manifest(remix, {"vite.config.ts": "export default defineConfig({ plugins: [remix()] });\n"}))
check("Remix is a Node server", plan.framework, "node-server")
check("Remix without start script: remix-serve", plan.start_command, "npx remix-serve ./build/server/index.js")
plan = make_build_plan(manifest(remix, {"vite.config.ts": "export default defineConfig({ plugins: [remix({ ssr: false })] });\n"}))
check("Remix SPA mode ships build/client", (plan.framework, plan.output_dir), ("vite", "build/client"))

plain = {"scripts": {"build": "vite build"}, "devDependencies": {"vite": "^6"}}
plan = make_build_plan(manifest(plain, {"vite.config.ts": "export default defineConfig({});\n"}))
check("plain Vite site unchanged", (plan.framework, plan.output_dir), ("vite", "dist"))
plan = make_build_plan(manifest(plain, {"vite.config.ts": "export default defineConfig({ build: { outDir: 'web' } });\n"}))
check("plain Vite outDir unchanged", plan.output_dir, "web")


# 2. real Docker builds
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


def build_and_run(zip_path: str, name: str, host_port: int) -> tuple[int, str, int, str]:
    app = None
    for found in inspect(zip_path):      # the React Router app, if the ZIP has a backend too
        if app is None or is_react_router(found):
            app = found
    if not is_react_router(app):
        app = inspect(zip_path)[0]
    folder = tempfile.mkdtemp()
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(folder)
    app_folder = os.path.join(folder, app.folder)
    plan = make_build_plan(app)
    print("  plan:", plan.framework, plan.build_command, "|", plan.start_command, "|", plan.output_dir, "| port", plan.port)
    with open(os.path.join(app_folder, "Dockerfile"), "w") as file:
        file.write(render_dockerfile(plan))
    built = docker("build", "-q", "-t", name, app_folder, timeout=900)
    if built.returncode != 0:
        print(built.stderr[-2000:])
        return 0, "", 0, ""
    docker("rm", "-f", name)
    docker("run", "-d", "--name", name, "-p", f"127.0.0.1:{host_port}:{plan.port}", name)
    home = get(f"http://127.0.0.1:{host_port}/")
    deep = get(f"http://127.0.0.1:{host_port}/about")
    docker("rm", "-f", name)
    docker("rmi", "-f", name)
    return home[0], home[1], deep[0], deep[1]


TEMPLATE = {
    "app/root.tsx": """import { Links, Meta, Outlet, Scripts } from "react-router";
export function Layout({ children }: { children: React.ReactNode }) {
  return (<html lang="en"><head><Meta /><Links /></head><body>{children}<Scripts /></body></html>);
}
export default function App() { return <Outlet />; }
""",
    "app/routes.ts": """import { type RouteConfig, index, route } from "@react-router/dev/routes";
export default [index("routes/home.tsx"), route("about", "routes/about.tsx")] satisfies RouteConfig;
""",
    "app/routes/home.tsx": 'export default function Home() { return <h1>home page here</h1>; }\n',
    "app/routes/about.tsx": 'export default function About() { return <h1>about page here</h1>; }\n',
    "vite.config.ts": 'import { reactRouter } from "@react-router/dev/vite";\nimport { defineConfig } from "vite";\nexport default defineConfig({ plugins: [reactRouter()] });\n',
    "tsconfig.json": json.dumps({"compilerOptions": {"jsx": "react-jsx", "module": "ESNext", "moduleResolution": "Bundler", "target": "ES2022", "strict": True, "skipLibCheck": True}}),
}


def template_zip(config: str) -> str:
    folder = tempfile.mkdtemp()
    package = dict(ROUTER_PACKAGE)
    package["dependencies"] = {k: "7.7.0" if "router" in k else v for k, v in package["dependencies"].items()}
    package["devDependencies"] = {"@react-router/dev": "7.7.0", "vite": "6.3.5", "typescript": "5.8.3",
                                  "@types/react": "19.1.8"}
    files = TEMPLATE | {"package.json": json.dumps(package, indent=2), "react-router.config.ts": config}
    for name, text in files.items():
        os.makedirs(os.path.dirname(os.path.join(folder, name)) or folder, exist_ok=True)
        with open(os.path.join(folder, name), "w") as file:
            file.write(text)
    subprocess.run(["npm", "install", "--package-lock-only", "--silent"], cwd=folder, check=True)
    path = tempfile.mktemp(suffix=".zip")
    with zipfile.ZipFile(path, "w") as archive:
        for root, _, names in os.walk(folder):
            for name in names:
                full = os.path.join(root, name)
                archive.write(full, os.path.relpath(full, folder))
    return path


if docker("info").returncode != 0:
    print("Docker isn't running: skipped the real builds")
else:
    print("building a server-rendered React Router app...")
    status, body, deep_status, deep_body = build_and_run(template_zip(SSR_CONFIG), "vd-try-rr-ssr", 18081)
    check("server rendered: home answers 200", status, 200)
    check("server rendered: home is rendered on the server", "home page here" in body, True)
    check("server rendered: /about rendered on the server", (deep_status, "about page here" in deep_body), (200, True))

    print("building a SPA-mode React Router app...")
    status, body, deep_status, deep_body = build_and_run(template_zip(SPA_CONFIG), "vd-try-rr-spa", 18082)
    check("SPA mode: home answers 200", status, 200)
    check("SPA mode: /about refresh gets index.html, not 404", deep_status, 200)

    if len(sys.argv) > 1:
        print("building", sys.argv[1], "...")
        status, body, deep_status, _ = build_and_run(sys.argv[1], "vd-try-rr-real", 18083)
        check("your app: home answers 200", status, 200)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
