"""Databases for apps that aren't Laravel (Node and Python).

- which database an app is written for (MySQL, PostgreSQL, MongoDB), from the files it ships
- the extra names a database we made is offered under (DB_USER, MYSQL_HOST...), because apps pick their own names
- the command that creates the app's tables (Prisma, Drizzle, Alembic, Flask-Migrate), when it has one

Only files from the ZIP are read here, never the user's real .env.
"""
import json
import os
import re

# frontends run in the browser, so they never talk to a database themselves
NO_DATABASE_FRAMEWORKS = {"vite", "static", "angular"}   # CHANGED (Angular): files in the browser, no server

# package name -> database. Only drivers: an ORM like Sequelize or SQLAlchemy works with several databases
NODE_DRIVERS = {
    "mysql": "mysql", "mysql2": "mysql", "@planetscale/database": "mysql",
    "pg": "postgres", "postgres": "postgres", "@neondatabase/serverless": "postgres", "@vercel/postgres": "postgres",
    "mongoose": "mongodb", "mongodb": "mongodb",
}
PYTHON_DRIVERS = {
    "pymysql": "mysql", "mysqlclient": "mysql", "mysql-connector-python": "mysql", "aiomysql": "mysql", "asyncmy": "mysql",
    "psycopg2": "postgres", "psycopg2-binary": "postgres", "psycopg": "postgres", "psycopg-binary": "postgres", "asyncpg": "postgres",
    "pymongo": "mongodb", "motor": "mongodb", "beanie": "mongodb", "mongoengine": "mongodb",
}
PRISMA_PROVIDERS = {"mysql": "mysql", "postgresql": "postgres", "cockroachdb": "postgres", "mongodb": "mongodb"}

# the first word of a database link -> database (mysql+pymysql://, postgresql+asyncpg://...)
URL_SCHEMES = {"mysql": "mysql", "mariadb": "mysql", "postgres": "postgres", "postgresql": "postgres",
               "mongodb": "mongodb", "mongodb+srv": "mongodb"}
URL_NAMES = ["DATABASE_URL", "DB_URL", "MYSQL_URL", "POSTGRES_URL", "MONGODB_URI", "MONGO_URI", "MONGO_URL", "DATABASE_URI", "DB_URI"]

# NEW (managed Postgres): these drivers only talk to Neon (over the web), never to a normal PostgreSQL server,
# so an app that only has one of them needs its own Neon database
NEON_ONLY_PACKAGES = {"@neondatabase/serverless", "@vercel/postgres"}
# any of these can talk to a normal PostgreSQL server
POSTGRES_SERVER_PACKAGES = {"pg", "postgres", "prisma", "@prisma/client", "pg-promise", "knex", "typeorm", "sequelize"}

# names apps use for each part of a MySQL connection. The values come from the database we made (DB_HOST...).
# Only names the user hasn't set get a value
ALIASES = {
    "DB_HOST": ["MYSQL_HOST", "MYSQLHOST", "DATABASE_HOST"],
    "DB_PORT": ["MYSQL_PORT", "MYSQLPORT", "DATABASE_PORT"],
    "DB_USERNAME": ["DB_USER", "MYSQL_USER", "MYSQLUSER", "DATABASE_USER", "DATABASE_USERNAME"],
    "DB_PASSWORD": ["DB_PASS", "MYSQL_PASSWORD", "MYSQLPASSWORD", "MYSQL_PASS", "DATABASE_PASSWORD"],
    "DB_DATABASE": ["DB_NAME", "MYSQL_DATABASE", "MYSQLDATABASE", "MYSQL_DB", "DATABASE_NAME"],
    "DATABASE_URL": ["MYSQL_URL", "MYSQL_URI", "DATABASE_URI", "DB_URI"],
}
# NEW (managed Postgres): the same for a PostgreSQL database. PGHOST and friends are read by the pg package itself.
# DIRECT_URL and the "non pooling" names come from Prisma, Neon, Supabase and Vercel setups
POSTGRES_ALIASES = {
    "DB_HOST": ["PGHOST", "POSTGRES_HOST", "DATABASE_HOST"],
    "DB_PORT": ["PGPORT", "POSTGRES_PORT", "DATABASE_PORT"],
    "DB_USERNAME": ["DB_USER", "PGUSER", "POSTGRES_USER", "DATABASE_USER", "DATABASE_USERNAME"],
    "DB_PASSWORD": ["DB_PASS", "PGPASSWORD", "POSTGRES_PASSWORD", "DATABASE_PASSWORD"],
    "DB_DATABASE": ["DB_NAME", "PGDATABASE", "POSTGRES_DATABASE", "POSTGRES_DB", "DATABASE_NAME"],
    "DATABASE_URL": ["POSTGRES_URL", "POSTGRES_PRISMA_URL", "POSTGRES_URL_NON_POOLING", "DIRECT_URL", "DATABASE_URL_UNPOOLED",
                     "DATABASE_URI", "DB_URI"],
}
ALL_ALIAS_NAMES = sorted({name for aliases in [ALIASES, POSTGRES_ALIASES] for names in aliases.values() for name in names})

# SQLAlchemy reads mysql:// as "use the mysqlclient driver". An app that installed another driver needs its name in the link.
# Checked in this order: an app with mysqlclient keeps plain mysql://
PYTHON_URL_DRIVERS = [("mysqlclient", None), ("pymysql", "pymysql"), ("mysql-connector-python", "mysqlconnector"),
                      ("aiomysql", "aiomysql"), ("asyncmy", "asyncmy")]
# NEW (managed Postgres): the same for postgresql://, which SQLAlchemy reads as "use psycopg2".
# Only for apps that use SQLAlchemy: an app that calls asyncpg itself wants the plain link
POSTGRES_URL_DRIVERS = [("psycopg2", None), ("psycopg2-binary", None), ("psycopg", "psycopg"), ("psycopg-binary", "psycopg"),
                        ("asyncpg", "asyncpg")]
SQLALCHEMY_PACKAGES = {"sqlalchemy", "sqlmodel", "flask-sqlalchemy"}


def read_text(path: str) -> str:
    if not os.path.isfile(path):
        return ""
    with open(path, errors="replace") as file:
        return file.read()


def node_packages(app_folder: str) -> set[str]:
    try:
        package_json = json.loads(read_text(os.path.join(app_folder, "package.json")) or "{}")
    except json.JSONDecodeError:
        return set()
    if not isinstance(package_json, dict):
        return set()
    names = set()
    for key in ["dependencies", "devDependencies"]:
        if isinstance(package_json.get(key), dict):
            names.update(package_json[key])
    return names


def python_packages(app_folder: str) -> set[str]:
    # requirements.txt lines, and the quoted names in pyproject.toml ("pymysql>=1.1", "psycopg[binary]"...)
    names = set()
    for line in read_text(os.path.join(app_folder, "requirements.txt")).splitlines():
        match = re.match(r"\s*([A-Za-z0-9_.\-]+)", line)
        if match and not line.strip().startswith(("#", "-")):
            names.add(match.group(1).lower().replace("_", "-"))
    for match in re.finditer(r"""["']([A-Za-z0-9_.\-]+)\s*(?:\[[^\]]*\])?\s*(?:[<>=!~;].*?)?["']""", read_text(os.path.join(app_folder, "pyproject.toml"))):
        names.add(match.group(1).lower().replace("_", "-"))
    return names


def prisma_schema(app_folder: str) -> str:
    for path in ["prisma/schema.prisma", "schema.prisma"]:
        text = read_text(os.path.join(app_folder, path))
        if text:
            return text
    folder = os.path.join(app_folder, "prisma", "schema")       # Prisma's schema split into several files
    if os.path.isdir(folder):
        return "\n".join(read_text(os.path.join(folder, name)) for name in sorted(os.listdir(folder)) if name.endswith(".prisma"))
    return ""


def env_example(app_folder: str) -> dict[str, str]:
    for file_name in [".env.example", ".env.sample", ".env.template"]:
        text = read_text(os.path.join(app_folder, file_name))
        if text:
            names = {}
            for line in text.splitlines():
                match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$", line)
                if match:
                    names[match.group(1)] = match.group(2).strip().strip("\"'")
            return names
    return {}


def database_from_url(url: str) -> str | None:
    if "://" not in url:
        return None
    scheme = url.split("://", 1)[0].lower()
    return URL_SCHEMES.get(scheme) or URL_SCHEMES.get(scheme.split("+")[0])


def app_database(framework: str | None, app_folder: str) -> str | None:
    """The database a Node or Python app is written for: "mysql", "postgres", "mongodb", or None (none, SQLite, or not sure)."""
    return database_evidence(framework, app_folder)[0]


# CHANGED (database summary): also says where we saw it, so the Deployment page can show "found mysql2"
def database_evidence(framework: str | None, app_folder: str) -> tuple[str | None, str | None]:
    """(database, where we saw it), e.g. ("mysql", "the mysql2 package"). (None, None) when there is none or we aren't sure."""
    if framework in NO_DATABASE_FRAMEWORKS or framework == "laravel":
        return None, None

    # 1. Prisma says it in its schema
    match = re.search(r"datasource\s+\w+\s*\{[^}]*?provider\s*=\s*\"(\w+)\"", prisma_schema(app_folder))
    if match:
        found = PRISMA_PROVIDERS.get(match.group(1).lower())
        return found, "your Prisma schema" if found else None

    # 2. the example link in .env.example (mysql://..., postgresql://...)
    example = env_example(app_folder)
    for name in URL_NAMES:
        found = database_from_url(example.get(name, ""))
        if found:
            return found, name + " in .env.example"

    # 3. the database driver the app installs. Two kinds of database = not sure, so we don't guess
    packages = {name: NODE_DRIVERS[name] for name in node_packages(app_folder) if name in NODE_DRIVERS}
    packages.update({name: PYTHON_DRIVERS[name] for name in python_packages(app_folder) if name in PYTHON_DRIVERS})
    if len(set(packages.values())) == 1:
        name = sorted(packages)[0]
        return packages[name], "the " + name + " package"
    return None, None


# NEW (managed Postgres): a PostgreSQL app that can only talk to Neon, so a database we make won't work for it
def needs_neon(app_folder: str) -> bool:
    packages = node_packages(app_folder)
    if "@prisma/adapter-neon" in packages:
        return True
    return bool(packages & NEON_ONLY_PACKAGES) and not packages & POSTGRES_SERVER_PACKAGES


def has_own_database_settings(env: dict[str, str]) -> bool:
    # any database setting the user gave (DATABASE_URL, DB_HOST, MYSQL_HOST, MONGODB_URI...) means they have their own
    names = ["DB_HOST", "DB_DATABASE", "DB_USERNAME", "DB_PASSWORD"] + URL_NAMES + ALL_ALIAS_NAMES
    return any(env.get(name, "").strip() for name in names)


def python_url(url: str, app_folder: str) -> str:
    # mysql://... -> mysql+pymysql://... when the app installed PyMySQL (and not mysqlclient)
    packages = python_packages(app_folder)
    # NEW (managed Postgres): postgresql://... -> postgresql+psycopg://... when the app uses SQLAlchemy with psycopg 3
    if url.startswith("postgresql://"):
        if not packages & SQLALCHEMY_PACKAGES:
            return url
        for package, driver in POSTGRES_URL_DRIVERS:
            if package in packages:
                return url if driver is None else "postgresql+" + driver + "://" + url.removeprefix("postgresql://")
        return url
    if not url.startswith("mysql://"):
        return url
    for package, driver in PYTHON_URL_DRIVERS:
        if package in packages:
            return url if driver is None else "mysql+" + driver + "://" + url.removeprefix("mysql://")
    return url


def runtime_names(framework: str | None, app_folder: str, env: dict[str, str]) -> dict[str, str]:
    """Extra variables for the app's container when it uses a database we made: the same connection
    under the other names apps use, and a link with the driver name for Python apps. Never saved anywhere."""
    if framework in NO_DATABASE_FRAMEWORKS or framework == "laravel" or not env.get("DB_HOST", "").strip():
        return {}
    extra = {}
    # CHANGED (managed Postgres): a PostgreSQL database gets the PostgreSQL names (PGHOST...), not MYSQL_HOST
    aliases = POSTGRES_ALIASES if env.get("DB_CONNECTION", "").strip().lower() == "pgsql" else ALIASES
    for source, names in aliases.items():
        value = env.get(source, "")
        for name in names:
            if value and not env.get(name, "").strip():
                extra[name] = value
    if framework in {"fastapi", "flask"} or python_packages(app_folder):
        managed_url = env.get("DATABASE_URL", "")
        for name in ["DATABASE_URL", "DB_URL"] + aliases["DATABASE_URL"]:
            value = extra.get(name) or env.get(name, "")
            if value and value == managed_url and python_url(value, app_folder) != value:
                extra[name] = python_url(value, app_folder)
    return extra


def migration_command(framework: str | None, app_folder: str) -> list[str] | None:
    """The command that creates the app's tables, run inside its container. None = the app has no migration tool we know."""
    if framework in NO_DATABASE_FRAMEWORKS or framework == "laravel":
        return None
    if prisma_schema(app_folder) and "prisma" in node_packages(app_folder):
        # --no-install: use the app's own Prisma version, never download another one
        migrations = os.path.join(app_folder, "prisma", "migrations")
        if os.path.isdir(migrations) and any(os.path.isdir(os.path.join(migrations, name)) for name in os.listdir(migrations)):
            return ["npx", "--no-install", "prisma", "migrate", "deploy"]
        # no migration files: make the tables match the schema. Without --accept-data-loss it refuses
        # any change that would delete data, so a redeploy never wipes the user's tables
        return ["npx", "--no-install", "prisma", "db", "push"]
    # NEW (managed Postgres): Drizzle. Its migration files are in a folder with meta/_journal.json in it
    if "drizzle-kit" in node_packages(app_folder) and any(
            os.path.isfile(os.path.join(app_folder, "drizzle.config." + ending)) for ending in ["ts", "js", "mjs", "cjs", "mts"]):
        for root, folders, files in os.walk(app_folder):
            folders[:] = [name for name in folders if name not in {"node_modules", ".git", ".next", "dist"}]
            if os.path.basename(root) == "meta" and "_journal.json" in files:
                return ["npx", "--no-install", "drizzle-kit", "migrate"]
        # no migration files: make the tables match the schema. Like Prisma, it asks before deleting data,
        # and with nobody to answer, it stops instead
        return ["npx", "--no-install", "drizzle-kit", "push"]
    packages = python_packages(app_folder)
    if "flask-migrate" in packages and os.path.isfile(os.path.join(app_folder, "migrations", "env.py")):
        return ["flask", "db", "upgrade"]
    if "alembic" in packages and os.path.isfile(os.path.join(app_folder, "alembic.ini")):
        return ["alembic", "upgrade", "head"]
    return None
