import json
from vibe_agent.generator.build_plan import BuildPlan

def render_static(plan: BuildPlan) -> str:
    return f"""FROM caddy:2-alpine
COPY . /usr/share/caddy
EXPOSE {plan.port}
"""

def node_base_image(plan: BuildPlan) -> str:
    # Bun apps run on Bun, not Node
    if plan.package_manager == "bun":
        return f"oven/bun:{plan.runtime_version}-alpine"
    return f"node:{plan.runtime_version}-alpine"

def node_setup_line(plan: BuildPlan) -> str:
    # node:alpine only ships npm; corepack switches on pnpm and yarn
    if plan.package_manager in ["pnpm", "yarn"]:
        return "RUN corepack enable\n"
    return ""

def render_node(plan: BuildPlan) -> str:
 # build step is optional (plain-JS Express needs none: Node runs .js files directly)
    build_line = ""
    if plan.build_command: 
        build_line = f"RUN {plan.build_command}\n"
    
    # "npm run start" -> ["npm", "run", "start"],
    # uses the start command given from the planner to create the actual docker command to start the container 
    cmd = json.dumps(plan.start_command.split())

    return f"""FROM {node_base_image(plan)}
WORKDIR /app
COPY . .
{node_setup_line(plan)}RUN {plan.install_command}
{build_line}ENV NODE_ENV=production
ENV PORT={plan.port}
EXPOSE {plan.port}
CMD {cmd}
"""

# NEW: a Vite app is usually a single-page app (React Router and the like): /login or /dashboard
# only exist inside index.html. Caddy's default config answers them with 404 when the page is
# opened or refreshed, so any path that isn't a real file gets index.html instead
SPA_CADDYFILE = [
    ":80 {",
    "root * /usr/share/caddy",
    "try_files {path} /index.html",
    "file_server",
    "}",
]


def write_caddyfile_line(lines: list[str]) -> str:
    # one RUN line that writes the Caddyfile inside the image
    quoted = " ".join("'" + line + "'" for line in lines)
    return "RUN printf '%s\\n' " + quoted + " > /etc/caddy/Caddyfile\n"


def render_vite(plan: BuildPlan) -> str:
    # stage 1 builds with Node; stage 2 ships only the built files with Caddy
    # NEW (Angular): built the same way. Its CLI would otherwise ask whether to share usage data
    quiet_line = "ENV NG_CLI_ANALYTICS=false\n" if plan.framework == "angular" else ""
    return f"""FROM {node_base_image(plan)} AS build
WORKDIR /app
COPY . .
{quiet_line}{node_setup_line(plan)}RUN {plan.install_command}
RUN {plan.build_command}

FROM caddy:2-alpine
COPY --from=build /app/{plan.output_dir} /usr/share/caddy
{write_caddyfile_line(SPA_CADDYFILE)}EXPOSE {plan.port}
"""

def render_fastapi(plan: BuildPlan) -> str:

    #because python slim doesn not have uv installed and only has pip
    #if the package manager for a python app is uv there will be an error 
    #uv and poetry build using a venv where all the files exist so they need to be handled different 
    #in order to handle a successful build
    #pip is already in python:slim, so no setup by default
    setup_line = ""
    if plan.package_manager == "uv":
       setup_line = (
            "COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv\n"
            'ENV PATH="/app/.venv/bin:$PATH"\n'
        )

    if plan.package_manager == "poetry":
        setup_line = (
            "RUN pip install --no-cache-dir poetry\n"
            "RUN poetry config virtualenvs.create false\n"
        )
    
        # Flask needs gunicorn to run in production; many apps don't list it
    extra_line = ""
    if plan.framework == "flask":
        if plan.package_manager == "uv":
            extra_line = "RUN uv pip install gunicorn\n"
        else:
            extra_line = "RUN pip install --no-cache-dir gunicorn\n"
    # "uvicorn main:app --host 0.0.0.0 --port 8000" -> ["uvicorn", "main:app", ...] 
    # this is what the start command looks like from the planner 
    cmd = json.dumps(plan.start_command.split())

    return f"""FROM python:{plan.runtime_version}-slim
WORKDIR /app
COPY . .
{setup_line}RUN {plan.install_command}
{extra_line}ENV PYTHONUNBUFFERED=1
EXPOSE {plan.port}
CMD {cmd}
"""

def render_laravel(plan: BuildPlan) -> str:
    # Laravel on FrankenPHP: PHP + web server in one image, no nginx needed.
    # stage 1 installs PHP packages, stage 2 builds CSS/JS (only if there's a package.json),
    # stage 3 is the image that actually runs.

    # stage 1: composer packages
    # --no-scripts: artisan can't run yet (no app code in this stage)
    # --ignore-platform-reqs: this composer image doesn't have every PHP extension; stage 3 does
    vendor_stage = f"""FROM composer:2 AS vendor
WORKDIR /app
COPY composer.json composer.lock* ./
RUN {plan.install_command} --no-scripts --no-interaction --ignore-platform-reqs
"""

    # stage 2: front-end assets (Vite writes them to public/build)
    # it gets vendor/ too, because some Laravel packages ship CSS that Vite imports
    assets_stage = ""
    copy_assets_line = ""
    if plan.build_command:
        assets_stage = f"""
FROM node:22-alpine AS assets
WORKDIR /app
COPY . .
COPY --from=vendor /app/vendor ./vendor
RUN {plan.build_command}
"""
        copy_assets_line = "COPY --from=assets /app/public/build ./public/build\n"

    # the start command chains two commands with &&, so it needs a shell to run
    cmd = json.dumps(["sh", "-c", plan.start_command])

    # stage 3: the running app
    run_stage = f"""
FROM dunglas/frankenphp:1-php{plan.runtime_version}
WORKDIR /app

# download Debian packages over https: over plain http some networks mix up the files, and the build fails
RUN find /etc/apt -type f \\( -name '*.sources' -o -name '*.list' \\) -exec sed -i 's|http://deb.debian.org|https://deb.debian.org|g' {{}} +

# PHP extensions most Laravel apps need (MySQL + Postgres drivers included)
RUN install-php-extensions pdo_mysql pdo_pgsql mbstring bcmath intl zip gd exif pcntl opcache

# safe production defaults; anything the user sets on the env vars page overrides these
ENV APP_ENV=production \\
    APP_DEBUG=false \\
    LOG_CHANNEL=stderr \\
    SESSION_DRIVER=file \\
    CACHE_STORE=file \\
    CACHE_DRIVER=file

COPY . .
COPY --from=vendor /app/vendor ./vendor
{copy_assets_line}
# remove package caches from the user's laptop (they can list dev-only packages like Pail that
# --no-dev didn't install), make the folders Laravel writes to, then register the app's packages
# (the step --no-scripts skipped). The .dockerignore already leaves these caches out; this is a backup.
RUN rm -f bootstrap/cache/packages.php bootstrap/cache/services.php \\
 && mkdir -p storage/framework/cache storage/framework/sessions storage/framework/views storage/logs bootstrap/cache \\
 && chmod -R 775 storage bootstrap/cache \\
 && php artisan package:discover --ansi

EXPOSE {plan.port}
CMD {cmd}
"""

    return vendor_stage + assets_stage + run_stage

DOCKERIGNORE = [
    # secrets
    "**/.env", "**/.env.*", "!**/.env.example",
    "**/*.pem", "**/*.key", "**/*.p12", "**/*.pfx", "**/id_rsa*",
    # databases and dumps
    "**/*.sql", "**/*.sqlite", "**/*.sqlite3", "**/*.db", "**/*.dump",
    # installed packages (reinstalled inside the image)
    "**/node_modules", "**/.venv", "**/venv", "**/__pycache__", "**/*.pyc",
    # build output (rebuilt inside the image)
    "**/.next",
    # junk
    "**/.git", "**/.DS_Store", "**/*.log", "**/.vscode", "**/.idea", "**/coverage",
    # the build files themselves
    "Dockerfile", ".dockerignore",
]

# extra ignores only for Laravel apps (kept separate so other apps' "vendor" folders aren't touched)
LARAVEL_DOCKERIGNORE = [
    "vendor",                   # reinstalled by composer inside the image
    "public/hot",               # left by "npm run dev": Laravel would look for a dev server and load no CSS
    "public/build",             # rebuilt inside the image
    "bootstrap/cache/*.php",    # cached config/routes from the user's laptop, with their local paths
    "storage/logs/*.log",
    "storage/framework/sessions/*",
    "storage/framework/views/*",
    "storage/framework/cache/data/*",
]

RENDERERS = {
    "static": render_static,
    "vite": render_vite,
    "angular": render_vite,     # NEW (Angular): built with Node, served by Caddy like a Vite site
    "next": render_node,
    "node-server": render_node,
    "fastapi": render_fastapi,
    "flask": render_fastapi,  
    "laravel": render_laravel,
}

def render_dockerfile(plan: BuildPlan) -> str:
    renderer = RENDERERS.get(plan.framework)
    if renderer is None:
        raise ValueError(f"No Dockerfile template for framework: {plan.framework}")
    return renderer(plan)

def render_dockerignore(plan: BuildPlan | None = None) -> str:
    # one pattern per line
    # pass the plan to get the Laravel extras; calling it with no plan works exactly like before
    patterns = DOCKERIGNORE
    if plan is not None and plan.framework == "laravel":
        patterns = DOCKERIGNORE + LARAVEL_DOCKERIGNORE
    return "\n".join(patterns) + "\n"