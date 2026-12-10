"""Find environment variables a user's app needs but their project doesn't have.

Two checks:
- before the build: things we know an app can't run without (Laravel's APP_KEY, its database settings)
- after a crash: error messages that name a missing variable, like KeyError: 'DATABASE_URL'

Only variable NAMES are read here. Values from the user's .env are never read.
"""
import os
import re

from vibe_agent.app_database import app_database, has_own_database_settings, needs_neon

NAME = r"[A-Z][A-Z0-9_]{2,}"          # DATABASE_URL, APP_KEY, ... (3+ characters, capitals)

# Laravel apps whose .env.example uses one of these connect to a database server,
# so they can't run without these settings (the default, sqlite, needs none of them)
LARAVEL_SERVER_DATABASES = {"mysql", "mariadb", "pgsql", "sqlsrv"}
LARAVEL_DATABASE_NAMES = ["DB_CONNECTION", "DB_HOST", "DB_PORT", "DB_DATABASE", "DB_USERNAME", "DB_PASSWORD"]

# NEW (managed databases): if any of these is set, the project already has (part of) a database of its own
DATABASE_SETTING_NAMES = ["DATABASE_URL", "DB_URL"] + LARAVEL_DATABASE_NAMES

# error messages that name the variable. group 1 is the name
CRASH_PATTERNS = [
    # Node / Prisma: Environment variable not found: DATABASE_URL
    r"Environment variable not found:\s*(" + NAME + r")",
    # common hand-written checks: Missing environment variable: X / Missing required env var X
    r"[Mm]issing (?:required )?(?:environment|env) var(?:iable)?s?:?\s*['\"`]?(" + NAME + r")",
    # pydantic-settings: "DATABASE_URL\n  Field required"
    r"^\s*(" + NAME + r")\s*\n\s+Field required",
]


# X is not set / X is missing / X is required / X must be set / X is undefined / X is not defined
GENERIC = r"\b(" + NAME + r")['\"`]?\s+(?:is not set|is missing|is required|must be set|is undefined|is not defined|not set)\b"


def is_set(env: dict[str, str], name: str) -> bool:
    return bool(env.get(name, "").strip())


def read_env_example(app_folder: str) -> dict[str, str]:
    # the example file the app ships ({name: example value}). the real .env is never read
    for file_name in [".env.example", ".env.sample", ".env.template"]:
        path = os.path.join(app_folder, file_name)
        if os.path.isfile(path):
            names = {}
            with open(path, errors="replace") as file:
                for line in file:
                    match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
                    if match:
                        names[match.group(1)] = match.group(2).strip().strip("\"'")
            return names
    return {}


def uses_own_tables(app_folder: str) -> bool:
    # a Laravel app that added its own migrations (products, orders...) needs a real database.
    # the 3 that ship with every new Laravel app (0001_01_01_...: users, cache, jobs) don't count,
    # because we run sessions and cache on files
    folder = os.path.join(app_folder, "database", "migrations")
    if not os.path.isdir(folder):
        return False
    for name in os.listdir(folder):
        if name.endswith(".php") and not name.startswith("0001_01_01_"):
            return True
    return False


# NEW (managed databases): the database type a Laravel app is set up for ("mysql", "sqlite"...), from the files it ships
def laravel_connection(app_folder: str) -> str:
    connection = read_env_example(app_folder).get("DB_CONNECTION", "").strip().lower()
    if connection:
        return connection
    path = os.path.join(app_folder, "config", "database.php")
    if os.path.isfile(path):
        with open(path, errors="replace") as file:
            # 'default' => env('DB_CONNECTION', 'mysql')
            match = re.search(r"""['"]default['"]\s*=>\s*env\(\s*['"]DB_CONNECTION['"]\s*,\s*['"](\w+)['"]""", file.read())
        if match:
            return match.group(1).lower()
    return "sqlite"                     # what new Laravel apps use


# NEW (managed databases): should we make a database without asking?
# CHANGED (managed Postgres): database_to_create below decides, and which kind
def should_create_database(framework: str | None, app_folder: str, env: dict[str, str]) -> bool:
    return database_to_create(framework, app_folder, env) is not None


# NEW (managed Postgres): the kind of database to make without asking: "mysql", "postgres", or None (don't make one).
# Only for an app with no database settings at all. SQL Server and MongoDB apps still bring their own
def database_to_create(framework: str | None, app_folder: str, env: dict[str, str]) -> str | None:
    if framework != "laravel":
        # CHANGED (non-Laravel databases): a Node or Python app written for MySQL gets one too.
        # CHANGED (managed Postgres): and one written for PostgreSQL, unless it can only talk to Neon
        if has_own_database_settings(env):
            return None
        engine = app_database(framework, app_folder)
        if engine == "postgres" and needs_neon(app_folder):
            return None
        return engine if engine in {"mysql", "postgres"} else None
    for name in DATABASE_SETTING_NAMES:
        if name == "DB_CONNECTION" and env.get(name, "").strip().lower() == "sqlite":
            continue                    # a SQLite file is never deployed, so this setting can't work here
        if is_set(env, name):
            return None
    connection = laravel_connection(app_folder)
    if connection in {"mysql", "mariadb"}:
        return "mysql"
    if connection == "pgsql":
        return "postgres"
    # a SQLite app with its own tables (products, orders...) needs a real database once deployed
    return "mysql" if connection == "sqlite" and uses_own_tables(app_folder) else None


# NEW (managed databases): is this project connected to a database server? (SQLite is a file, not a server)
def has_database(env: dict[str, str]) -> bool:
    connection = env.get("DB_CONNECTION", "").strip().lower()
    if connection == "sqlite":
        return False
    return connection in LARAVEL_SERVER_DATABASES or any(is_set(env, name) for name in ["DATABASE_URL", "DB_URL", "DB_HOST"])


def missing_before_build(framework: str | None, app_folder: str, env: dict[str, str]) -> list[str]:
    missing = []
    # CHANGED (non-Laravel databases): a Node or Python MySQL app with no database at all (we couldn't make one)
    # is asked for its link. The Deployment page offers "Create a database for me" for it
    # CHANGED (managed Postgres): and a PostgreSQL app we could have made one for
    if framework != "laravel" and app_database(framework, app_folder) in {"mysql", "postgres"} and not has_own_database_settings(env) \
            and not needs_neon(app_folder):
        missing.append("DATABASE_URL")
    if framework == "laravel":
        # without APP_KEY every page is a 500 error, but the app still "starts", so we check first
        if not is_set(env, "APP_KEY"):
            missing.append("APP_KEY")

        # the database: the user's SQLite file is never deployed (it's their local data),
        # so an app with its own tables needs a database server, and one set to mysql/pgsql needs its settings
        if not is_set(env, "DB_URL"):
            example = read_env_example(app_folder)
            connection = (env.get("DB_CONNECTION") or example.get("DB_CONNECTION") or "sqlite").strip().lower()
            if connection in LARAVEL_SERVER_DATABASES or uses_own_tables(app_folder):
                for name in LARAVEL_DATABASE_NAMES:
                    if name == "DB_PORT":
                        continue                # Laravel has a default port
                    if name == "DB_CONNECTION" and env.get("DB_CONNECTION", "").strip().lower() in LARAVEL_SERVER_DATABASES:
                        continue
                    if name == "DB_CONNECTION" or not is_set(env, name):
                        missing.append(name)
    return missing


def missing_from_crash(logs: str, env: dict[str, str], example_names: list[str] | None = None) -> list[str]:
    found = []

    def add(name: str) -> None:
        if not is_set(env, name) and name not in found:
            found.append(name)

    # Python: os.environ["X"] -> KeyError: 'X'
    if "os.environ" in logs or "<frozen os>" in logs or "environ[" in logs:
        for name in re.findall(r"KeyError: ['\"](" + NAME + r")['\"]", logs):
            add(name)

    for pattern in CRASH_PATTERNS:
        for name in re.findall(pattern, logs, flags=re.MULTILINE):
            add(name)

    # "X is not set", "X is missing", "X is required"...: only trusted when X is in the app's .env.example
    # or the same line talks about env, because "API_KEY is not defined" can also be a plain code variable
    for line in logs.splitlines():
        for name in re.findall(GENERIC, line):
            if name in (example_names or []) or re.search(r"\benv\b|environment|process\.env|os\.getenv", line, re.IGNORECASE):
                add(name)

    # Laravel
    if "MissingAppKeyException" in logs or "No application encryption key has been specified" in logs:
        add("APP_KEY")

    # supabase-js: "supabaseUrl is required." / "supabaseKey is required."
    for word, guess in [("supabaseUrl", "SUPABASE_URL"), ("supabaseKey", "SUPABASE_ANON_KEY")]:
        if word + " is required" in logs:
            matches = [name for name in (example_names or []) if guess.split("_", 1)[1] in name and "SUPABASE" in name]
            for name in matches or [guess]:
                add(name)

    return found


def local_address_warnings(env: dict[str, str]) -> list[str]:
    # a database on "localhost" is the user's own computer. inside the deployed app, localhost is the app itself
    warnings = []
    for name, value in env.items():
        if re.search(r"(URL|URI|HOST)$", name) and re.search(r"\b(localhost|127\.0\.0\.1)\b", value):
            warnings.append(
                name + " points to localhost. Once deployed, localhost means your app itself, not your computer, "
                "so use your hosted database's address (for example from Aiven, Supabase, Neon or PlanetScale)."
            )
    return warnings
