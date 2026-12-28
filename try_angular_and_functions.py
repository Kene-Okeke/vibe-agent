"""Three fixes, from one user's project: an Angular app with a bgg-proxy/ folder (a Scaleway serverless function).
1. a lock file is only taken from a folder above an app when that app is in a workspace (built from the root)
2. Angular apps are built with ng build and their dist/<name>/browser folder is served (was: the source, by Caddy)
3. a serverless function folder inside another app is left out, with a reason, and the rest is deployed
Run: uv run python try_angular_and_functions.py"""
import json
import os
import tempfile
import zipfile

os.environ["API_URL"] = "http://127.0.0.1:1"      # nothing listens here
os.environ["WORKER_TOKEN"] = "test"
import worker
from vibe_agent.inspector.inspector import inspect, find_apps, add_lockfiles
from vibe_agent.generator import planner
from vibe_agent.generator.planner import make_build_plan, check_llm_answers, is_dev_command
from vibe_agent.generator.render import render_dockerfile

results = []
def check(name, got, want):
    results.append(got == want)
    print(("PASS " if got == want else "FAIL ") + name + ("" if got == want else f"\n     got  {got!r}\n     want {want!r}"))

def make_zip(files: dict[str, str]) -> str:
    path = os.path.join(tempfile.mkdtemp(), "a.zip")
    with zipfile.ZipFile(path, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return path

def by_folder(manifests):
    return {manifest.folder: manifest for manifest in manifests}

def angular_json(name="boardgame-matcher", builder="@angular/build:application", options=None, **extra):
    build = {"builder": builder, "options": {"browser": "src/main.ts", "tsConfig": "tsconfig.app.json"} | (options or {})}
    return json.dumps({"version": 1, "projects": {name: {"projectType": "application", "architect": {"build": build}}}} | extra)

ANGULAR_PACKAGE = json.dumps({
    "name": "boardgame-matcher",
    "scripts": {"ng": "ng", "start": "ng serve", "build": "ng build", "test": "ng test",
                "test:proxy": 'node --test "bgg-proxy/*.test.js"'},
    "dependencies": {"@angular/core": "^21.0.0", "@angular/common": "^21.0.0", "rxjs": "~7.8.0"},
    "devDependencies": {"@angular/build": "^21.0.0", "@angular/cli": "^21.0.0", "typescript": "~5.9.0"},
})
PROXY_PACKAGE = json.dumps({"name": "bgg-proxy", "version": "1.0.0", "private": True, "type": "module",
                            "description": "Proxy for Scaleway Serverless Functions", "engines": {"node": ">=22"}})
PROXY_HANDLER = "import { cookies } from './bgg-cookies.js';\nexport function bggUrlFor(event) { return '' }\nexport async function handle(event) {\n  return { statusCode: 200, body: '' };\n}\n"

# the user's layout: Angular at the top, its built copy in dist/, the proxy in bgg-proxy/
USER_PROJECT = {
    "package.json": ANGULAR_PACKAGE,
    "package-lock.json": "{}",
    "angular.json": angular_json(),
    "tsconfig.json": "{}",
    "src/main.ts": "bootstrapApplication(App)",
    "src/index.html": "<app-root></app-root>",
    "public/favicon.ico": "x",
    "dist/boardgame-matcher/browser/index.html": "<html>",
    "bgg-proxy/package.json": PROXY_PACKAGE,
    "bgg-proxy/handler.js": PROXY_HANDLER,
    "bgg-proxy/bgg-cookies.js": "export const cookies = {};",
    "bgg-proxy/handler.test.js": "import { test } from 'node:test'; test('x', () => {})",
    "scripts/bgg-smoke-test.mjs": "await fetch('https://boardgamegeek.com')",
}

print("--- the user's project")
apps = by_folder(inspect(make_zip(USER_PROJECT)))
check("two folders found", sorted(apps), ["", "bgg-proxy/"])
check("the proxy has no lock file of its own (was: the Angular app's)", apps["bgg-proxy/"].lockfile, None)
check("the Angular app keeps its own", apps[""].lockfile, "package-lock.json")
check("the proxy is left out, as a serverless function", apps["bgg-proxy/"].skip_reason is not None, True)
check("and the reason names it", "bgg-proxy/ is a serverless function" in (apps["bgg-proxy/"].skip_reason or ""), True)
check("the Angular app isn't left out", apps[""].skip_reason, None)
plan = make_build_plan(apps[""])
check("framework: angular (was: the LLM's guess, static)", plan.framework, "angular")
check("strict install, its lock file is right there", plan.install_command, "npm ci")
check("built with its build script", plan.build_command, "npm run build")
check("served from dist/<name>/browser", plan.output_dir, "dist/boardgame-matcher/browser")
check("nothing to start: Caddy serves the files", (plan.start_command, plan.port), (None, 80))
dockerfile = render_dockerfile(plan)
check("Dockerfile builds with Node", "RUN npm ci\nRUN npm run build" in dockerfile, True)
check("and serves the built site with Caddy", "COPY --from=build /app/dist/boardgame-matcher/browser /usr/share/caddy" in dockerfile, True)
check("opening /some-page gets the app, not a 404", "try_files {path} /index.html" in dockerfile, True)
check("the Angular CLI doesn't ask about usage data", "ENV NG_CLI_ANALYTICS=false" in dockerfile, True)
check("it counts as the page the project's address opens", worker.shows_pages(apps[""]), True)
from vibe_agent.app_database import NO_DATABASE_FRAMEWORKS
check("it never gets a database", "angular" in NO_DATABASE_FRAMEWORKS, True)

print("--- 1. lock files from a folder above")
names = ["shop/package.json", "shop/package-lock.json", "shop/proxy/package.json"]
found = {app["folder"]: app["lockfile"] for app in add_lockfiles(find_apps(names), names)}
check("a folder inside another app, no workspace -> no lock file", found["shop/proxy/"], None)
names = ["m/package.json", "m/pnpm-lock.yaml", "m/apps/web/package.json", "m/apps/api/package.json"]
found = {app["folder"]: app["lockfile"] for app in add_lockfiles(find_apps(names, ["m/"]), names, ["m/"])}
check("an app in a workspace -> the workspace root's lock file, as before", found, {"m/apps/web/": "pnpm-lock.yaml", "m/apps/api/": "pnpm-lock.yaml"})
names = ["m/package.json", "m/package-lock.json", "m/apps/web/package.json", "m/apps/web/yarn.lock"]
found = {app["folder"]: app["lockfile"] for app in add_lockfiles(find_apps(names, ["m/"]), names, ["m/"])}
check("its own lock file still comes first", found["m/apps/web/"], "yarn.lock")
names = ["m/package.json", "m/pnpm-lock.yaml", "m/apps/web/package.json"]
found = {app["folder"]: app["lockfile"] for app in add_lockfiles(find_apps(names, ["m/"]), names)}
check("no workspace roots given -> nothing from above", found["m/apps/web/"], None)
workspace = {
    "package.json": json.dumps({"name": "root", "workspaces": ["apps/*"]}), "package-lock.json": "{}",
    "apps/web/package.json": json.dumps({"name": "web", "devDependencies": {"vite": "6"}, "scripts": {"build": "vite build"}}),
    "apps/web/index.html": "<html>",
}
web = by_folder(inspect(make_zip(workspace)))["apps/web/"]
check("a real npm workspace still gets npm ci from the root", (web.lockfile, make_build_plan(web).install_command), ("package-lock.json", "npm ci"))
plain = by_folder(inspect(make_zip({"site/package.json": ANGULAR_PACKAGE, "site/package-lock.json": "{}", "site/angular.json": angular_json(),
                                    "site/api/package.json": json.dumps({"name": "api", "dependencies": {"express": "4"}, "scripts": {"start": "node server.js"}}),
                                    "site/api/server.js": "require('express')().listen(3000)"})))
check("an Express folder inside an app: relaxed install (was: npm ci, which failed)", make_build_plan(plain["site/api/"]).install_command, "npm install")

print("--- 2. Angular")
def angular_plan(files):
    return make_build_plan(by_folder(inspect(make_zip(files)))[""])
base = {"package.json": ANGULAR_PACKAGE, "package-lock.json": "{}", "src/main.ts": "x", "src/index.html": "<app-root>"}
plan = angular_plan(base | {"angular.json": angular_json(builder="@angular-devkit/build-angular:application")})
check("the older package name of the same builder -> <outputPath>/browser", plan.output_dir, "dist/boardgame-matcher/browser")
plan = angular_plan(base | {"angular.json": angular_json(builder="@angular-devkit/build-angular:browser", options={"outputPath": "dist/shop"})})
check("the older browser builder writes the site straight into outputPath", plan.output_dir, "dist/shop")
plan = angular_plan(base | {"angular.json": angular_json(builder="@angular-devkit/build-angular:browser")})
check("... and without outputPath, dist/<name>", plan.output_dir, "dist/boardgame-matcher")
plan = angular_plan(base | {"angular.json": angular_json(options={"outputPath": "./www/"})})
check("outputPath set -> <outputPath>/browser", plan.output_dir, "www/browser")
plan = angular_plan(base | {"angular.json": angular_json(options={"outputPath": {"base": "out", "browser": ""}})})
check("outputPath as {base, browser: ''} -> the base itself", plan.output_dir, "out")
plan = angular_plan(base | {"angular.json": angular_json(options={"outputPath": {"base": "out", "browser": "public"}})})
check("outputPath as {base, browser} -> both", plan.output_dir, "out/public")
outside = by_folder(inspect(make_zip(base | {"angular.json": angular_json(options={"outputPath": "../outside"})})))[""]
check("an outputPath outside the app -> not trusted, the LLM decides", planner.detect_framework(outside), planner.UNKNOWN)
two = json.dumps({"version": 1, "defaultProject": "admin", "projects": {
    "ui-kit": {"projectType": "library", "architect": {"build": {"builder": "@angular/build:ng-packagr"}}},
    "shop": {"projectType": "application", "architect": {"build": {"builder": "@angular/build:application"}}},
    "admin": {"projectType": "application", "architect": {"build": {"builder": "@angular/build:application"}}}}})
check("defaultProject wins", angular_plan(base | {"angular.json": two}).output_dir, "dist/admin/browser")
check("else the first application, libraries skipped",
      angular_plan(base | {"angular.json": two.replace('"defaultProject": "admin", ', "")}).output_dir, "dist/shop/browser")
package = json.loads(ANGULAR_PACKAGE); del package["scripts"]["build"]
check("no build script -> npx ng build", angular_plan(base | {"package.json": json.dumps(package), "angular.json": angular_json()}).build_command, "npx ng build")
ssr_package = json.loads(ANGULAR_PACKAGE); ssr_package["dependencies"]["@angular/ssr"] = "^21.0.0"
ssr_package["scripts"]["serve:ssr:boardgame-matcher"] = "node dist/boardgame-matcher/server/server.mjs"
ssr = base | {"package.json": json.dumps(ssr_package), "angular.json": angular_json(options={"server": "src/main.server.ts", "ssr": {"entry": "src/server.ts"}, "outputMode": "server"})}
plan = angular_plan(ssr)
check("server rendering -> a Node server", plan.framework, "node-server")
check("started with the server ng build makes (not 'npm run start', which is ng serve)", plan.start_command, "node dist/boardgame-matcher/server/server.mjs")
check("and built first", plan.build_command, "npm run build")
check("it still counts as pages", worker.shows_pages(by_folder(inspect(make_zip(ssr)))[""]), True)
prerender = base | {"angular.json": angular_json(options={"ssr": {"entry": "src/server.ts"}, "outputMode": "static"})}
check("outputMode static: only pages made at build time -> served by Caddy", angular_plan(prerender).framework, "angular")
check("'ng serve' is a development command", is_dev_command("ng serve"), True)
no_config = by_folder(inspect(make_zip(base | {"angular.json": "{ not json"})))[""]
check("an unreadable angular.json -> not called Angular", planner.detect_framework(no_config), planner.UNKNOWN)

print("--- the LLM can't call a folder with no index.html 'static'")
app = by_folder(inspect(make_zip(base | {"angular.json": "{ not json"})))[""]
try:
    check_llm_answers(app, {"framework": "static"}, ["framework"])
    check("refused", False, True)
except ValueError as error:
    check("refused", "no index.html" in str(error), True)
site = by_folder(inspect(make_zip({"package.json": '{"name": "x", "scripts": {"lint": "eslint ."}}', "index.html": "<html>"})))[""]
check("with an index.html at the top it's allowed", check_llm_answers(site, {"framework": "static"}, ["framework"]), {"framework": "static"})

print("--- 3. serverless functions")
def left_out(folder_files, top=None):
    files = {"package.json": ANGULAR_PACKAGE, "angular.json": angular_json()} if top is None else top
    for name, text in folder_files.items():
        files["fn/" + name] = text
    return by_folder(inspect(make_zip(files)))["fn/" if top is None else ""].skip_reason is not None
fn_package = json.dumps({"name": "fn", "type": "module"})
check("export async function handle(event) -> left out", left_out({"package.json": fn_package, "handler.js": PROXY_HANDLER}), True)
check("AWS style exports.handler -> left out", left_out({"package.json": fn_package, "index.js": "exports.handler = async (event) => ({})"}), True)
check("export const handler -> left out", left_out({"package.json": fn_package, "src/fn.ts": "export const handler = async () => ({})"}), True)
check("with SDK packages (not servers) -> still left out",
      left_out({"package.json": json.dumps({"name": "fn", "dependencies": {"@aws-sdk/client-s3": "3"}}), "index.mjs": "export const handler = async () => 1"}), True)
check("a server that listens -> kept", left_out({"package.json": fn_package, "handler.js": PROXY_HANDLER, "server.js": "http.createServer(handle).listen(8080)"}), False)
check("a start script -> kept", left_out({"package.json": json.dumps({"name": "fn", "scripts": {"start": "node handler.js"}}), "handler.js": PROXY_HANDLER}), False)
check("Express -> kept", left_out({"package.json": json.dumps({"name": "fn", "dependencies": {"express": "4"}}), "handler.js": PROXY_HANDLER}), False)
check("no handler exported -> kept (not sure)", left_out({"package.json": fn_package, "lib.js": "export const add = (a, b) => a + b"}), False)
check("a handler only in a test file -> kept", left_out({"package.json": fn_package, "handler.test.js": PROXY_HANDLER}), False)
check("the only app in the ZIP (not inside another) -> kept",
      left_out({}, top={"package.json": fn_package, "handler.js": PROXY_HANDLER}), False)

print("--- the worker leaves it out and deploys the rest")
deployed = []
def fake_deploy(unpacked, manifest, tag, env, step, progress, project_id, **options):
    deployed.append(manifest.folder)
    return {"folder": manifest.folder, "success": True, "url": "http://x", "logs": "", "port": 80}
class Log:
    def __init__(self): self.lines = []
    def set_stage(self, stage): pass
    def log(self, text, level=None): self.lines.append((level, text))
real_deploy, real_address = worker.deploy_one_app, worker.give_public_address
worker.deploy_one_app = fake_deploy
worker.give_public_address = lambda service, subdomain, position, main, progress: service | {"url": "https://bgm.vibedeploy.org"}
try:
    log = Log()
    outcome = worker.deploy_all_apps({"deployment_id": 70, "project_id": 32, "subdomain": "bgm"}, make_zip(USER_PROJECT), {}, lambda name: None, log)
    check("only the Angular app is built", deployed, [""])
    check("the deployment succeeds", outcome["success"], True)
    check("the live link is the Angular app's", outcome["url"], "https://bgm.vibedeploy.org")
    check("the page says what was left out and why",
          any(level == "warn" and text.startswith("Skipped bgg-proxy/: bgg-proxy/ is a serverless function") for level, text in log.lines), True)
    deployed.clear()
    outcome = worker.deploy_all_apps({"deployment_id": 71, "project_id": 32, "subdomain": "bgm"},
                                     make_zip({"web/index.html": "<html>", "web/fn/package.json": fn_package, "web/fn/handler.js": PROXY_HANDLER}),
                                     {}, lambda name: None, Log())
    check("a static site + a function -> the site is deployed", (deployed, outcome["success"]), (["web/"], True))
finally:
    worker.deploy_one_app, worker.give_public_address = real_deploy, real_address

print()
print(f"{sum(results)}/{len(results)} passed")
