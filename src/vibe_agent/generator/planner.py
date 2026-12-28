import json
import re
import os 
from vibe_agent.manifest import Manifest
from vibe_agent.generator.build_plan import BuildPlan
from vibe_agent.llm import ask_llm
from vibe_agent.generator.llm_fallback import build_llm_prompt

FRAMEWORK_BY_PACKAGE = {
    "next": "next",
    "vite": "vite",
    "express": "node-server",
    "fastify": "node-server",
    "@nestjs/core": "node-server",
    "koa": "node-server",
    "hono": "node-server",
}

LOCKFILE_TO_MANAGER = {
    "package-lock.json": "npm",
    "pnpm-lock.yaml": "pnpm",
    "yarn.lock": "yarn",
    "uv.lock": "uv",
    "poetry.lock": "poetry",
   "bun.lock": "bun",
    "bun.lockb": "bun",
}

INSTALL_WITH_LOCKFILE = {
    "npm": "npm ci",
    "pnpm": "pnpm install --frozen-lockfile",
    "yarn": "yarn install --immutable",
    "bun": "bun install --frozen-lockfile",
    "pip": "pip install --no-cache-dir -r requirements.txt",
    "uv": "uv sync --frozen",
    "poetry": "poetry install --no-root",
}

INSTALL_WITHOUT_LOCKFILE = {
    "npm": "npm install",
    "pnpm": "pnpm install",
    "yarn": "yarn install",
    "bun": "bun install",
    "pip": "pip install --no-cache-dir -r requirements.txt",
    "uv": "uv sync",
    "poetry": "poetry install --no-root",
}

RUN_SCRIPT = {
    "npm": "npm run",
    "pnpm": "pnpm run",
    "yarn": "yarn",
    "bun": "bun run",
}

# how each package manager runs a package's tool directly (no script needed)
EXEC_TOOL = {
    "npm": "npx",
    "pnpm": "pnpm exec",
    "yarn": "yarn",
    "bun": "bunx",
}

FASTAPI_MODULES = {
    "main.py": "main",
    "app/main.py": "app.main",
    "src/main.py": "src.main",
    "app.py": "app",
}

# where Flask apps usually live → the module gunicorn should load
FLASK_MODULES = {
    "app.py": "app",
    "wsgi.py": "wsgi",
    "main.py": "main",
    "app/__init__.py": "app",
}

# words that mean "development mode": never used in production
DEV_WORDS = ["nodemon", "--watch", "--reload", "next dev", "ng serve"]   # CHANGED (Angular): its "start" script

NODE_ENTRY_FILES = ["server.js", "index.js", "app.js", "src/server.js", "src/index.js"]

UNKNOWN = "unknown"

PORT_BY_FRAMEWORK = {
    "next": 3000,          # Next.js default
    "node-server": 3000,   # common Express default
    "fastapi": 8000,       # must match --port 8000 in the uvicorn command
    "vite": 80,            # Caddy serves the built files on port 80
    "angular": 80,         # NEW (Angular): same, Caddy
    "static": 80,          # same: Caddy
    "flask": 5000,         
    "laravel": 8080,       # FrankenPHP listens on 8080
}

DEFAULT_RUNTIME = {
    "node": "22",
    "python": "3.12",
    "bun": "1",
    "php": "8.3",
}

# PHP versions the FrankenPHP image ships (dunglas/frankenphp:1-php8.x)
PHP_VERSIONS_WE_RUN = ["8.2", "8.3", "8.4"]

# Laravel: cache config at START (not build), because APP_KEY and the database
# settings only exist as env vars when the container runs
# CHANGED (managed databases): migrate moved out of here. The worker now runs it in the "database" stage
# (builder/database.py), so its output shows on the page and a failure is reported
LARAVEL_START = "php artisan config:cache && frankenphp php-server --root public/ --listen :8080"

def read_package_json(manifest: Manifest) -> dict:
    text = manifest.marker_files.get("package.json")
    if text is None:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}


def read_composer_json(manifest: Manifest) -> dict:
    # same idea as read_package_json, for PHP's composer.json
    text = manifest.marker_files.get("composer.json")
    if text is None:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {}


def read_requirements_txt(manifest: Manifest) ->list[str]:
    text = manifest.marker_files.get("requirements.txt")
    if text is None:
        return []
    
    names = []

    #now we go through each line
    for line in text.splitlines():
        line = line.strip()

        if not line or line.startswith("#") or line.startswith("-"):
            continue
        
        match = re.match(r"[A-Za-z0-9_.\-]+", line) 
            #this is called regex we check each line 
            #and return on the characters within the square brackets and cuts of at anything thats not there
        
        if match:
            names.append(match.group(0).lower())
    return names

def workspace_app_path(manifest: Manifest) -> str | None:
    # normal app → None; monorepo app → its path from the workspace root, e.g. "apps/web"
    if manifest.workspace_root is None:
        return None
    app_path = os.path.relpath(manifest.folder, manifest.workspace_root)
    if app_path == ".":
        return None          # the app IS the root, so treat it like a normal app
    return app_path

# NEW (React Router): React Router v7 in framework mode (and Remix, which it grew out of) builds with Vite,
# but it is not a plain Vite site. It writes build/client and build/server, not dist/, and with
# server rendering on (the default) it is a Node server that must keep running
REACT_ROUTER_PACKAGES = ["@react-router/dev", "@remix-run/dev"]
REACT_ROUTER_CONFIGS = ["react-router.config.ts", "react-router.config.js", "react-router.config.mjs"]


def is_react_router(manifest: Manifest) -> bool:
    package_json = read_package_json(manifest)
    dependencies = package_json.get("dependencies", {}) | package_json.get("devDependencies", {})
    for name in REACT_ROUTER_PACKAGES:
        if name in dependencies:
            return True
    return False


def is_remix(manifest: Manifest) -> bool:
    package_json = read_package_json(manifest)
    dependencies = package_json.get("dependencies", {}) | package_json.get("devDependencies", {})
    return "@remix-run/dev" in dependencies


def react_router_config(manifest: Manifest) -> str:
    names = REACT_ROUTER_CONFIGS
    if is_remix(manifest):
        names = ["vite.config.ts", "vite.config.js", "vite.config.mjs"]      # Remix sets ssr in its Vite plugin
    for name in names:
        text = manifest.marker_files.get(name)
        if text:
            return text
    return ""


def without_comments(text: str) -> str:
    # so "// set ssr: false for SPA mode" in a comment doesn't count
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return re.sub(r"(^|[^:])//.*", r"\1", text)


def react_router_is_spa(manifest: Manifest) -> bool:
    # server rendering is on unless the config says ssr: false
    return re.search(r"\bssr\s*:\s*false\b", without_comments(react_router_config(manifest))) is not None


def react_router_build_dir(manifest: Manifest) -> str:
    # "build" unless the config sets buildDirectory
    match = re.search(r"buildDirectory\s*:\s*['\"]([^'\"]+)['\"]", without_comments(react_router_config(manifest)))
    if match:
        return match.group(1).removeprefix("./").rstrip("/")
    return "build"


# NEW (Angular): it builds with its own CLI (ng build) into a folder angular.json names, and is not caught by any
# package above (it has no vite or express). Without this the LLM guessed "static" and the live link showed
# Caddy's "Caddy works!" page: the source code was served, and there is no index.html at the top of an Angular app
ANGULAR_APPLICATION_BUILDERS = ["@angular-devkit/build-angular:application", "@angular/build:application"]


def is_angular(manifest: Manifest) -> bool:
    package_json = read_package_json(manifest)
    dependencies = package_json.get("dependencies", {}) | package_json.get("devDependencies", {})
    return "@angular/core" in dependencies and "angular.json" in manifest.files


def angular_build_target(manifest: Manifest) -> tuple[str, dict]:
    # (project name, its "build" target) for the app angular.json builds: defaultProject, else the first
    # application. ("", {}) when angular.json is missing or unreadable
    try:
        config = json.loads(manifest.marker_files.get("angular.json") or "{}")
    except json.JSONDecodeError:
        return "", {}
    projects = config.get("projects") if isinstance(config, dict) else None
    if not isinstance(projects, dict) or not projects:
        return "", {}
    names = [name for name, project in projects.items()
             if isinstance(project, dict) and project.get("projectType", "application") == "application"]
    if not names:
        return "", {}
    name = config.get("defaultProject") if config.get("defaultProject") in names else names[0]
    targets = projects[name].get("architect") or projects[name].get("targets") or {}
    build = targets.get("build") if isinstance(targets, dict) else None
    return name, build if isinstance(build, dict) else {}


SAFE_VERSION = re.compile(r"[A-Za-z0-9._/-]{1,40}")


def safe_version(pinned: str, default: str) -> str:
    # a runtime version is pasted into "FROM <image>:{version}-...". Keep it to version-ish characters so a
    # crafted .nvmrc / .python-version can't break onto a new Dockerfile line; fall back to the default otherwise
    version = pinned.strip().removeprefix("v")
    return version if SAFE_VERSION.fullmatch(version) else default


def clean_folder(path: str) -> str | None:
    # "./dist/app/" -> "dist/app"; None for anything that leaves the app's folder
    # SECURITY: reject a newline too. output_dir is pasted into "COPY --from=build /app/{output_dir} ...", so an
    # interior newline could add a second COPY line (e.g. from another tenant's image). A real folder never has one
    if "\n" in path or "\r" in path:
        return None
    path = path.strip().removeprefix("./").rstrip("/")
    if not path or path.startswith("/") or ".." in path.split("/"):
        return None
    return path


def angular_output(manifest: Manifest) -> tuple[str, str | None] | None:
    # (folder with the files for the browser, folder with the server or None), from the app's folder.
    # The newer "application" builder (Angular 17+) puts them in <outputPath>/browser and <outputPath>/server;
    # the older "browser" builder writes the site straight into outputPath. The default is dist/<project name>
    name, build = angular_build_target(manifest)
    if not name:
        return None
    builder = build.get("builder", "")
    options = build.get("options") or {}
    output = options.get("outputPath")
    browser, server = "browser", "server"
    if isinstance(output, dict):
        base = output.get("base") or f"dist/{name}"
        browser = output.get("browser", "browser")
        server = output.get("server", "server")
    else:
        base = output if isinstance(output, str) and output else f"dist/{name}"
        if builder not in ANGULAR_APPLICATION_BUILDERS:
            browser = ""          # the older builder: the site is outputPath itself
    base = clean_folder(base)
    if base is None:
        return None
    site = f"{base}/{browser}" if browser else base
    # server rendering: only the application builder, with ssr on and not "only make static pages"
    runs_server = (builder in ANGULAR_APPLICATION_BUILDERS and options.get("ssr")
                   and options.get("outputMode") != "static")
    return clean_folder(site), (f"{base}/{server}/server.mjs" if runs_server else None)


def angular_server_file(manifest: Manifest) -> str | None:
    output = angular_output(manifest)
    return output[1] if output else None


# NEW (plain Node): the file a command like "node server.js" or "node --enable-source-maps dist/index.js" runs
def node_file_in(command: str) -> str | None:
    words = command.split()
    if not words or words[0] != "node":
        return None
    for word in words[1:]:
        if not word.startswith("-"):
            return word.removeprefix("./")
    return None


# NEW (plain Node): a server written with Node's own http module, so no Express or similar to spot it by.
# Sure only when the start script runs a file with node (or one the build makes), or, with no scripts at all,
# a server.js / app.js / index.js sits next to package.json. A frontend always has a build script, so it never
# reaches the second case
def is_plain_node_server(manifest: Manifest, package_json: dict) -> bool:
    scripts = package_json.get("scripts", {})
    start = scripts.get("start", "")
    file = node_file_in(start)
    if file is not None:
        if is_dev_command(start):
            return False
        return file in manifest.files or file + ".js" in manifest.files or "build" in scripts
    if not scripts:
        return any(name in manifest.files for name in ["server.js", "app.js", "index.js"])
    return False


def detect_framework(manifest: Manifest) -> str | None:
    #framework: Literal["next", "vite", "node-server", "fastapi", "static"]

    # Laravel first: a Laravel app ALSO has a package.json with vite in it
    # (only to build its CSS/JS), so checking package.json first would call it "vite"
    composer_json = read_composer_json(manifest)
    if "laravel/framework" in composer_json.get("require", {}):
        return "laravel"

    package_json = read_package_json(manifest)
    if package_json:
        dependencies = package_json.get("dependencies", {})| package_json.get("devDependencies",{}) 
            # | means join dependecies and devDependencies 
        
        # NEW (Angular): before the packages below. With server rendering it runs as a Node server.
        # Only when angular.json says where it builds to; otherwise the LLM fallback decides
        output = angular_output(manifest) if is_angular(manifest) else None
        if output and output[0]:
            if output[1]:
                return "node-server"
            return "angular"

        # React Router before Vite: its apps have vite too. SPA mode is static files like a Vite site;
        # with server rendering it runs as a Node server
        if is_react_router(manifest):
            if react_router_is_spa(manifest):
                return "vite"
            return "node-server"

        for package_name, framework in FRAMEWORK_BY_PACKAGE.items():
            if package_name in dependencies:
                return framework
    
    # Python rules will go here (after read_requirements(using a seperate function for read requirements.txt))
    requirements = read_requirements_txt(manifest)
    if "fastapi" in requirements:
        return "fastapi"

    if "flask" in requirements:          # ← add
        return "flask"

    # NEW (plain Node): after every named framework, so those always win
    if package_json and is_plain_node_server(manifest, package_json):
        return "node-server"

    if manifest.app_type == "static":
        return "static"

    #if nothing matched then return none 
    return UNKNOWN


def detect_package_manager(manifest:Manifest) -> str | None:
    if manifest.lockfile in LOCKFILE_TO_MANAGER:
        return LOCKFILE_TO_MANAGER[manifest.lockfile]

    # 3. defaults by app type
    if manifest.app_type == "node":
        return "npm"

    if manifest.app_type == "python":
        return "pip"

    if manifest.app_type == "static":
        return None

    return UNKNOWN #llm comes in if the funciton reaches unknown


def pick_install_command(package_manager: str | None, has_lockfile: bool) -> str | None:
    # static site: nothing to install
    if package_manager is None:
        return None

    # unknown package manager: can't pick a command
    if package_manager == UNKNOWN:
        return UNKNOWN

    # lockfile exists: strict install (exact versions)
    if has_lockfile:
        return INSTALL_WITH_LOCKFILE.get(package_manager, UNKNOWN)

    # no lockfile: relaxed install
    return INSTALL_WITHOUT_LOCKFILE.get(package_manager, UNKNOWN)


def detect_build_command(manifest: Manifest, framework: str, package_manager: str | None) -> str | None:
    if framework == UNKNOWN:
        return UNKNOWN

    if framework in ["static", "fastapi", "flask"]:
        return None

    scripts = read_package_json(manifest).get("scripts", {})
    app_path = workspace_app_path(manifest)
    # the tool that builds it when there's no build script. NEW (Angular): ng, also with server rendering
    tool = "ng" if is_angular(manifest) else framework if framework in ["next", "vite"] else None

    # monorepo app: build THIS workspace, while standing at the workspace root
    if app_path is not None:
        if package_manager != "npm":
            return UNKNOWN          # v1: only npm workspaces; the LLM fallback can try the rest
        if "build" in scripts:
            return f"npm run build -w {app_path}"
        if tool:
            return f"npm exec -w {app_path} -- {tool} build"
        return None

    # normal app (unchanged from before)
    if "build" in scripts:
        return f"{RUN_SCRIPT.get(package_manager, 'npm run')} build"

    if tool:
        return f"{EXEC_TOOL.get(package_manager, 'npx')} {tool} build"

    return None
# this check is for the llm , start command is something that could be wrong and we have to check 
# if the js file exists in the file path - thisb lets us know if the llm really got the strat command to prevent crashes 

def start_file_exists(manifest: Manifest, start_command: str) -> bool:
    for word in start_command.split():
        if word.endswith(".js"):
            # found the filename: is it really in the project?
            if word in manifest.files:
                return True      # case 1: file exists ✅
            else:
                return False     # case 2: file made up ❌

    # case 3: no .js word at all (e.g. "npm run start"), nothing to check
    return True

def check_llm_answers(manifest: Manifest, llm_answers: dict, unknowns: list[str]) -> dict:
    # 1. keep ONLY the fields we asked for, and make sure each one was answered
    checked = {}
    for name in unknowns:
        if name not in llm_answers:
            raise ValueError(f"LLM didn't answer: {name}")
        checked[name] = llm_answers[name]

    # NEW (Angular): "static" serves the folder as it is, so with no index.html at its top the live link shows the
    # web server's own placeholder page. Seen when the LLM called an Angular app static. A clear failure is better
    if checked.get("framework") == "static" and "index.html" not in manifest.files:
        raise ValueError("LLM said static, but there's no index.html to serve")

    # 2. if the LLM gave a start command, it must be production-safe and real
    start_command = checked.get("start_command")
    if start_command:
        if is_dev_command(start_command):
            raise ValueError(f"LLM gave a dev command: {start_command}")
        if not start_file_exists(manifest, start_command):
            raise ValueError(f"LLM named a file that doesn't exist: {start_command}")

    # 3. passed every check: safe to use
    return checked

def fill_unknowns_with_llm(manifest: Manifest,answers:dict, unknowns:list[str]) -> dict:
    # ask the LLM; a timeout or network error means it couldn't help
    try:
        prompt = build_llm_prompt(manifest,answers,unknowns)
        llm_answers = ask_llm(prompt)
    except Exception as error:
       raise ValueError(f"Couldn't work out: {', '.join(unknowns)} (LLM unavailable: {error})")

    # judge the reply (raises ValueError if it's wrong)
    checked = check_llm_answers(manifest, llm_answers, unknowns)

       # the rules' answers, with the gaps filled in
    return answers | checked

def is_dev_command(command: str) -> bool:
    for word in DEV_WORDS:
        if word in command:
            return True
    return False

def detect_start_command(manifest: Manifest, framework: str, package_manager: str | None) -> str | None:
    if framework == UNKNOWN:
        return UNKNOWN

    if framework in ["vite", "static", "angular"]:
        return None

    scripts = read_package_json(manifest).get("scripts", {})
    app_path = workspace_app_path(manifest)

    # monorepo app: start THIS workspace, while standing at the workspace root
    if app_path is not None and framework in ["next", "node-server"]:
        if package_manager != "npm":
            return UNKNOWN          # v1: only npm workspaces; the LLM fallback can try the rest
        if "start" in scripts and not is_dev_command(scripts["start"]):
            return f"npm run start -w {app_path}"
        return UNKNOWN

    if framework == "next":
        if "start" in scripts:
            return f"{RUN_SCRIPT.get(package_manager, 'npm run')} start"
        return f"{EXEC_TOOL.get(package_manager, 'npx')} next start"

    if framework == "fastapi":
        for path, module in FASTAPI_MODULES.items():
            if path in manifest.files:
                return f"uvicorn {module}:app --host 0.0.0.0 --port 8000"
        return UNKNOWN

    if framework == "flask":
        for path, module in FLASK_MODULES.items():
            if path in manifest.files:
                return f"gunicorn {module}:app --bind 0.0.0.0:5000"
        return UNKNOWN

    if framework == "node-server":
        # NEW (Angular with server rendering): the server ng build makes. Its "start" script is ng serve, for development
        server = angular_server_file(manifest) if is_angular(manifest) else None
        if server:
            return f"node {server}"

        if "start" in scripts and not is_dev_command(scripts["start"]):
            return f"{RUN_SCRIPT.get(package_manager, 'npm run')} start"

        # React Router with server rendering: its own server runs the built app
        if is_react_router(manifest):
            server = f"./{react_router_build_dir(manifest)}/server/index.js"
            serve = "remix-serve" if is_remix(manifest) else "react-router-serve"
            return f"{EXEC_TOOL.get(package_manager, 'npx')} {serve} {server}"

        # ↓ only reached if the line above did NOT return, so it works like "else"
        dev_script = scripts.get("dev", "")
        for word in dev_script.split():
            if word.endswith(".js"):
                return f"node {word}"

        # ↓ only reached if no .js file was in the dev script
        for name in NODE_ENTRY_FILES:
            if name in manifest.files:
                return f"node {name}"

        # ↓ only reached if none of the common files exist
        return UNKNOWN

    return UNKNOWN
 
def detect_port(framework: str) -> int | str:
    # look up the framework's port; UNKNOWN if it's not in the table
    return PORT_BY_FRAMEWORK.get(framework, UNKNOWN)

def detect_output_dir(manifest: Manifest, framework: str) -> str | None:
    if framework == "static":
        return "."

    # NEW (Angular): from angular.json
    if framework == "angular":
        output = angular_output(manifest)      # never None here: detect_framework checked it
        app_path = workspace_app_path(manifest)
        return f"{app_path}/{output[0]}" if app_path is not None else output[0]

    if framework != "vite":
        return None

    # Vite: a custom outDir from its config, otherwise "dist"
    out = "dist"
    # React Router in SPA mode writes the site to build/client
    if is_react_router(manifest):
        out = react_router_build_dir(manifest) + "/client"
    for name in ["vite.config.ts", "vite.config.js", "vite.config.mjs"]:
        if is_react_router(manifest):
            break      # its outDir is ignored: React Router picks the folders itself
        config = manifest.marker_files.get(name)
        if config:
            match = re.search(r"outDir\s*:\s*['\"]([^'\"]+)['\"]", config)
            if match:
                out = match.group(1)
                break

    # monorepo app: the output sits INSIDE the app's folder
    app_path = workspace_app_path(manifest)
    full = f"{app_path}/{out}" if app_path is not None else out
    # SECURITY: outDir comes from the project's own vite.config; the regex that read it can capture a newline,
    # which would inject a second line into "COPY --from=build /app/{output_dir} ...". clean_folder rejects a
    # newline (and anything that leaves the app folder); fall back to the normal Vite output when it does
    return clean_folder(full) or "dist"



def detect_runtime_version(manifest: Manifest, framework: str, package_manager: str | None) -> str | None:
    # can't tell what the app is → can't tell what it runs on
    if framework == UNKNOWN:
        return UNKNOWN

    # static: nothing runs, so no runtime needed
    if framework == "static":
        return None

    # Bun apps run on Bun, not Node
    if package_manager == "bun":
        return DEFAULT_RUNTIME["bun"]

    # Python: .python-version if the project has one, otherwise the default
    if framework in ["fastapi", "flask"]:
        pinned = manifest.marker_files.get(".python-version")
        if pinned:
            return safe_version(pinned, DEFAULT_RUNTIME["python"])
        return DEFAULT_RUNTIME["python"]

    # everything else runs on Node: .nvmrc if present, otherwise the default
    pinned = manifest.marker_files.get(".nvmrc")
    if pinned:
        return safe_version(pinned, DEFAULT_RUNTIME["node"])
    return DEFAULT_RUNTIME["node"]


def detect_php_version(manifest: Manifest) -> str:
    # composer.json says e.g. "php": "^8.3" or ">=8.2" → take the first "8.x"
    wanted = read_composer_json(manifest).get("require", {}).get("php", "")
    match = re.search(r"(\d+\.\d+)", wanted)
    if match is None:
        return DEFAULT_RUNTIME["php"]

    version = match.group(1)
    if version in PHP_VERSIONS_WE_RUN:
        return version

    # older than we ship (e.g. "^8.1") → the oldest we have; "^8.1" allows it
    if version < PHP_VERSIONS_WE_RUN[0]:
        return PHP_VERSIONS_WE_RUN[0]

    # anything else we don't recognise → our default
    return DEFAULT_RUNTIME["php"]


# NEW (managed databases): the oldest PHP a rule like "^8.2|^8.4" or ">=8.4.1" accepts, as (8, 2) or (8, 4)
def oldest_php_allowed(rule: str) -> tuple[int, int] | None:
    oldest = None
    for part in re.split(r"\|\|?", rule):                       # | and || both mean "or"
        part = re.sub(r"(<=?|!=)\s*[\d.*]+", "", part)         # upper limits don't say what the oldest is
        match = re.search(r"(\d+)(?:\.(\d+))?", part)
        if match:
            version = (int(match.group(1)), int(match.group(2) or 0))
            if oldest is None or version < oldest:
                oldest = version
    return oldest


# NEW (managed databases): composer.json can allow PHP 8.3 while the exact packages in composer.lock need 8.4
# (it happens when the app was made on a newer PHP). Then the app stops with a syntax error.
# Moves up to the first version we run that all the packages accept. Never moves down
def php_version_for_lock(version: str, lock_text: str) -> str:
    try:
        packages = json.loads(lock_text).get("packages", [])   # not packages-dev: we don't install those
        needed = tuple(int(number) for number in version.split("."))
        for package in packages:
            rule = package.get("require", {}).get("php", "")
            needed = max(needed, oldest_php_allowed(rule) or needed)
    except (ValueError, AttributeError, TypeError):
        return version                                         # a broken lock file: keep what we had
    for choice in PHP_VERSIONS_WE_RUN:
        if tuple(int(number) for number in choice.split(".")) >= needed:
            return choice
    return version                                             # it needs a newer PHP than we run


def make_laravel_plan(manifest: Manifest) -> BuildPlan:
    # PHP packages: composer, without dev tools, with a fast autoloader
    install_command = "composer install --no-dev --optimize-autoloader"

    # front-end assets: only if the app has a package.json (Vite builds CSS/JS into public/build)
    build_command = None
    if "package.json" in manifest.marker_files:
        if "package-lock.json" in manifest.files:
            build_command = "npm ci && npm run build"
        else:
            build_command = "npm install && npm run build"

    return BuildPlan(
        framework="laravel",
        runtime_version=detect_php_version(manifest),
        package_manager="composer",
        has_lockfile="composer.lock" in manifest.files,
        install_command=install_command,
        build_command=build_command,
        start_command=LARAVEL_START,
        output_dir=None,                       # Laravel serves public/ itself, nothing to copy out
        port=PORT_BY_FRAMEWORK["laravel"],
        confidence="high",
    )


def make_build_plan(manifest: Manifest) -> BuildPlan:
    # 1. what kind of app is this?
    framework = detect_framework(manifest)

    # Laravel has its own recipe (composer + optional npm), so it gets its own plan
    if framework == "laravel":
        return make_laravel_plan(manifest)

    # 2. how are its packages installed?
    package_manager = detect_package_manager(manifest)
    has_lockfile = manifest.lockfile is not None
    install_command = pick_install_command(package_manager, has_lockfile)

    # 3. how is it built and started?
    build_command = detect_build_command(manifest, framework, package_manager)
    start_command = detect_start_command(manifest, framework, package_manager)

    # 4. where are the built files, which port, which runtime?
    output_dir = detect_output_dir(manifest, framework)
    port = detect_port(framework)
    runtime_version = detect_runtime_version(manifest, framework, package_manager)


    answers = {
        "framework": framework,
        "install_command": install_command,
        "build_command": build_command,
        "start_command": start_command,
        "port": port,
        "runtime_version": runtime_version,
    }

    unknowns = []
    for name, value in answers.items():
        if value == UNKNOWN:
            unknowns.append(name)

    # 6. everything decided by rules, so we're confident
    confidence = "high"

    if unknowns:
       answers = fill_unknowns_with_llm(manifest,answers, unknowns)
       confidence = "medium"

       output_dir = detect_output_dir(manifest, answers["framework"])

    # 7. create the plan: pydantic checks every field here
    return BuildPlan(
        framework=answers["framework"],
        runtime_version=answers["runtime_version"],
        package_manager=package_manager,
        has_lockfile=has_lockfile,
        install_command=answers["install_command"],
        build_command=answers["build_command"],
        start_command=answers["start_command"],
        output_dir=output_dir,
        port=answers["port"],
        confidence=confidence,
    )