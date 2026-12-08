# NEW (non-Laravel databases): tests for Node and Python apps that need a database.
# Needs no API, no Docker and no AI: those parts are replaced with stand-ins.
# The .sql import part runs against a real MySQL if TEST_MYSQL_PORT is set (for example a local MariaDB on 3399
# with a database, user and password all as below), and is skipped otherwise.
import json
import os
import subprocess
import tempfile
os.environ["API_URL"] = "http://127.0.0.1:1"      # nothing listens here, so a real request can't get through
os.environ["WORKER_TOKEN"] = "test"
from types import SimpleNamespace
import worker
import vibe_agent.builder.data_import as data_import
from vibe_agent.app_database import app_database, migration_command, runtime_names
from vibe_agent.missing_env import missing_before_build, should_create_database

results = []
def check(name, got, want):
    ok = got == want; results.append(ok); print(("PASS " if ok else "FAIL ") + name, "->", got)

def make_app(files: dict[str, str]):
    folder = tempfile.mkdtemp()
    for path, text in files.items():
        full = os.path.join(folder, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as file:
            file.write(text)
    return folder

def node(*packages, dev=(), extra=None):
    files = {"package.json": json.dumps({"dependencies": {p: "1" for p in packages}, "devDependencies": {p: "1" for p in dev}})}
    files.update(extra or {})
    return make_app(files)

def prisma(provider):
    return 'generator client {\n  provider = "prisma-client-js"\n}\ndatasource db {\n  provider = "' + provider + '"\n  url = env("DATABASE_URL")\n}\n'

print("--- which database an app is written for")
check("Express + mysql2 -> mysql", app_database("node-server", node("express", "mysql2")), "mysql")
check("Express + pg -> postgres", app_database("node-server", node("express", "pg")), "postgres")
check("Express + mongoose -> mongodb", app_database("node-server", node("express", "mongoose")), "mongodb")
check("Express with no database -> None", app_database("node-server", node("express")), None)
check("Sequelize alone (could be anything) -> None", app_database("node-server", node("express", "sequelize")), None)
check("both mysql2 and pg -> None, we don't guess", app_database("node-server", node("mysql2", "pg")), None)
check("Prisma schema says mysql -> mysql", app_database("next", node("next", "@prisma/client", dev=["prisma"], extra={"prisma/schema.prisma": prisma("mysql")})), "mysql")
check("Prisma postgresql beats a mysql2 package", app_database("next", node("mysql2", extra={"prisma/schema.prisma": prisma("postgresql")})), "postgres")
check("Prisma sqlite -> None", app_database("next", node("next", extra={"prisma/schema.prisma": prisma("sqlite")})), None)
check(".env.example link: mysql+pymysql -> mysql", app_database("fastapi", make_app({"requirements.txt": "fastapi\nsqlalchemy\n", ".env.example": "DATABASE_URL=mysql+pymysql://u:p@localhost/db\n"})), "mysql")
check(".env.example link: postgresql+asyncpg -> postgres", app_database("fastapi", make_app({".env.example": "DATABASE_URL=postgresql+asyncpg://u:p@h/db"})), "postgres")
check(".env.example link: sqlite -> None", app_database("flask", make_app({"requirements.txt": "flask\nflask-sqlalchemy\n", ".env.example": "DATABASE_URL=sqlite:///app.db"})), None)
check("Flask + PyMySQL -> mysql", app_database("flask", make_app({"requirements.txt": "Flask==3.0\nPyMySQL>=1.1\n"})), "mysql")
check("FastAPI + psycopg2-binary -> postgres", app_database("fastapi", make_app({"requirements.txt": "fastapi\npsycopg2-binary==2.9\n"})), "postgres")
check("pyproject: mysqlclient -> mysql", app_database("fastapi", make_app({"pyproject.toml": '[project]\ndependencies = [\n  "fastapi>=0.1",\n  "mysqlclient",\n]\n'})), "mysql")
check("a Vite frontend never has one", app_database("vite", node("vite", "mysql2")), None)
check("Laravel is handled elsewhere", app_database("laravel", node("mysql2")), None)

print("--- when to make one")
check("mysql app, nothing set -> make one", should_create_database("node-server", node("express", "mysql2"), {}), True)
check("only unrelated variables set -> make one", should_create_database("node-server", node("express", "mysql2"), {"JWT_SECRET": "x"}), True)
for name in ["DATABASE_URL", "DB_HOST", "MYSQL_HOST", "DB_USER", "MYSQL_PASSWORD"]:
    check("the user set " + name + " -> no", should_create_database("node-server", node("express", "mysql2"), {name: "x"}), False)
check("postgres app -> no, we only make MySQL", should_create_database("node-server", node("express", "pg"), {}), False)
check("no database at all -> no", should_create_database("node-server", node("express"), {}), False)
check("couldn't make one -> ask for DATABASE_URL", missing_before_build("node-server", node("express", "mysql2"), {}), ["DATABASE_URL"])
check("has one -> nothing to ask", missing_before_build("node-server", node("express", "mysql2"), {"DATABASE_URL": "mysql://x"}), [])
check("postgres app -> nothing asked before the build", missing_before_build("node-server", node("express", "pg"), {}), [])

print("--- the same database under the names the app uses")
MANAGED = {"DATABASE_URL": "mysql://u:pw@h:3308/d", "DB_URL": "mysql://u:pw@h:3308/d", "DB_CONNECTION": "mysql", "DB_HOST": "h", "DB_PORT": "3308", "DB_DATABASE": "d", "DB_USERNAME": "u", "DB_PASSWORD": "pw"}
names = runtime_names("node-server", node("express", "mysql2"), MANAGED)
check("DB_USER, DB_PASS, DB_NAME, MYSQL_HOST", [names.get(n) for n in ["DB_USER", "DB_PASS", "DB_NAME", "MYSQL_HOST", "MYSQL_PORT"]], ["u", "pw", "d", "h", "3308"])
check("Node keeps mysql:// as it is", "DATABASE_URL" in names, False)
check("a name the user set is never changed", runtime_names("node-server", node("mysql2"), {**MANAGED, "DB_USER": "mine"}).get("DB_USER"), None)
check("no database -> nothing added", runtime_names("node-server", node("mysql2"), {}), {})
check("frontends get nothing", runtime_names("vite", node("vite"), MANAGED), {})
names = runtime_names("fastapi", make_app({"requirements.txt": "fastapi\nsqlalchemy\npymysql\n"}), MANAGED)
check("Python + PyMySQL -> mysql+pymysql://", (names["DATABASE_URL"], names["DB_URL"]), ("mysql+pymysql://u:pw@h:3308/d", "mysql+pymysql://u:pw@h:3308/d"))
check("Python + mysqlclient -> mysql:// stays", "DATABASE_URL" in runtime_names("flask", make_app({"requirements.txt": "flask\nmysqlclient\npymysql\n"}), MANAGED), False)
check("Python + aiomysql -> mysql+aiomysql://", runtime_names("fastapi", make_app({"requirements.txt": "aiomysql\n"}), MANAGED)["DATABASE_URL"], "mysql+aiomysql://u:pw@h:3308/d")
check("the user's own postgres link is never touched", runtime_names("fastapi", make_app({"requirements.txt": "pymysql\n"}), {**MANAGED, "DATABASE_URL": "postgresql://mine"}).get("DATABASE_URL"), None)

print("--- how the tables are made")
check("Prisma with migrations -> migrate deploy", migration_command("node-server", node("@prisma/client", dev=["prisma"], extra={"prisma/schema.prisma": prisma("mysql"), "prisma/migrations/20240101_init/migration.sql": "CREATE TABLE x (id int);"})), ["npx", "--no-install", "prisma", "migrate", "deploy"])
check("Prisma without migrations -> db push (no data loss)", migration_command("next", node("@prisma/client", dev=["prisma"], extra={"prisma/schema.prisma": prisma("mysql")})), ["npx", "--no-install", "prisma", "db", "push"])
check("Prisma schema but no prisma package -> None", migration_command("next", node("next", extra={"prisma/schema.prisma": prisma("mysql")})), None)
check("Alembic -> alembic upgrade head", migration_command("fastapi", make_app({"requirements.txt": "fastapi\nalembic\n", "alembic.ini": "[alembic]"})), ["alembic", "upgrade", "head"])
check("Flask-Migrate -> flask db upgrade", migration_command("flask", make_app({"requirements.txt": "flask\nFlask-Migrate\n", "migrations/env.py": ""})), ["flask", "db", "upgrade"])
check("plain mysql2 -> None", migration_command("node-server", node("express", "mysql2")), None)

print("--- whole deploys (Docker and the API replaced)")
class Log:
    def __init__(self): self.stages = []; self.lines = []; self.summaries = []
    def set_stage(self, stage): self.stages.append(stage)
    def set_database(self, summary): self.summaries.append(summary)
    def log(self, text, level=None): self.lines.append(text)
    def flush(self): pass

API_MANAGED = {**MANAGED, "DB_DATABASE": "proj_5_abcdef12"}
def deploy(framework, folder, env, migrate=None, api_ok=True, imported=None):
    seen = SimpleNamespace(calls=[], envs=[], commands=[], imports=[])
    def post(path, body):
        seen.calls.append(path)
        if not api_ok: return 503, None
        if path.endswith("/database"): return 200, {"created": True, "env": API_MANAGED}
        if path.endswith("/ensure-secrets"): return 200, {"generated": [], "env": {}}
        return 204, None
    def run(tag, port, runtime_env):
        seen.envs.append(dict(runtime_env)); return {"ok": True, "url": "http://x", "container_id": "box", "logs": ""}
    def run_app_migrations(container_id, command, on_line):
        seen.commands.append(command); return migrate or {"ok": True, "logs": "done"}
    def import_with_mysql(env, path):
        seen.imports.append(os.path.basename(path)); return imported or {"status": "imported", "message": ""}
    worker.post = post; worker.run = run; worker.run_app_migrations = run_app_migrations; worker.import_with_mysql = import_with_mysql
    worker.generate = lambda manifest, app_folder: {"error": None, "dockerfile": "FROM x", "dockerignore": "", "port": 80, "build_args": {}, "runtime_env": {}, "plan": SimpleNamespace(framework=framework)}
    worker.build = lambda *args, **kwargs: {"ok": True, "logs": "built"}
    worker.is_running = lambda container_id: True
    worker.container_logs = lambda container_id: ""
    worker.remove_container = lambda container_id: None
    log = Log()
    outcome = worker.deploy_one_app(folder, SimpleNamespace(folder=""), "tag", env, lambda text: None, log, 5)
    return outcome, seen, log

outcome, seen, log = deploy("node-server", node("express", "mysql2", extra={"schema.sql": "CREATE TABLE users (id int);\nINSERT INTO users VALUES (1);"}), {})
check("Express + mysql2: database made, deployed", (outcome["success"], "Created a database for you" in log.lines), (True, True))
check("it starts with the database, also as DB_USER", (seen.envs[0]["DATABASE_URL"], seen.envs[0]["DB_USER"]), ("mysql://u:pw@h:3308/d", "u"))
check("its schema.sql is loaded", (seen.imports, "Loaded your data from schema.sql" in log.lines), (["schema.sql"], True))

outcome, seen, log = deploy("node-server", node("express", "mysql2"), {})
check("no .sql file -> nothing to load, still live", (outcome["success"], seen.imports, seen.commands), (True, [], []))

app = node("next", "@prisma/client", dev=["prisma"], extra={"prisma/schema.prisma": prisma("mysql"), "seed.sql": "INSERT INTO x VALUES (1);"})
outcome, seen, log = deploy("next", app, {})
check("Prisma: tables made with db push, no .sql import", (outcome["success"], seen.commands, seen.imports), (True, [["npx", "--no-install", "prisma", "db", "push"]], []))
outcome, seen, log = deploy("next", app, {}, migrate={"ok": False, "logs": "Error: P3005 data loss"})
check("Prisma fails -> clear reason", (outcome["success"], outcome["reason"]), (False, worker.MIGRATION_REASON))
outcome, seen, log = deploy("next", app, {}, migrate={"ok": False, "logs": "npm error could not determine executable to run"})
check("Prisma not installed in the app -> warn and carry on", (outcome["success"], any("couldn't run prisma" in t for t in log.lines)), (True, True))

outcome, seen, log = deploy("fastapi", make_app({"requirements.txt": "fastapi\nsqlalchemy\npymysql\n"}), {})
check("FastAPI + PyMySQL: starts with mysql+pymysql://", seen.envs[0]["DATABASE_URL"], "mysql+pymysql://u:pw@h:3308/d")
check("but the log never shows the password", any("pw" in t for t in log.lines), False)

outcome, seen, log = deploy("node-server", node("express", "pg"), {})
check("Postgres app: no database made, the page says what to do", (outcome["success"], any(p.endswith("/database") for p in seen.calls), any("PostgreSQL" in t for t in log.lines)), (True, False, True))
outcome, seen, log = deploy("node-server", node("express", "pg"), {"DATABASE_URL": "postgresql://neon"})
check("Postgres app with its own link: no warning", any("PostgreSQL" in t for t in log.lines), False)

outcome, seen, log = deploy("node-server", node("express", "mysql2"), {}, api_ok=False)
check("couldn't make one -> we ask for DATABASE_URL", (outcome["success"], outcome.get("missing_env")), (False, ["DATABASE_URL"]))

outcome, seen, log = deploy("vite", node("vite", "react"), {})
check("a frontend: nothing about databases", (outcome["success"], seen.calls[:1], "No database to set up" in log.lines), (True, [], True))

print("--- what the Deployment page says about the database")
outcome, seen, log = deploy("node-server", node("express", "mysql2", extra={"schema.sql": "CREATE TABLE users (id int);"}), {})
check("found it, and where", "Your app uses MySQL (found in the mysql2 package)" in log.lines, True)
check("summary: before the build, then after", log.summaries, ["MySQL · created for you", "MySQL · created for you · data loaded from schema.sql"])
outcome, seen, log = deploy("next", node("next", "@prisma/client", dev=["prisma"], extra={"prisma/schema.prisma": prisma("mysql")}), {})
check("Prisma: found in the schema, tables created", ("Your app uses MySQL (found in your Prisma schema)" in log.lines, log.summaries[-1]), (True, "MySQL · created for you · tables created"))
outcome, seen, log = deploy("node-server", node("express", "mysql2"), dict(API_MANAGED))
check("second deploy: the database we made", (log.summaries[-1], "Using the database we made for you" in log.lines), ("MySQL · made by vibe-deploy", True))
outcome, seen, log = deploy("node-server", node("express", "pg"), {"DATABASE_URL": "postgresql://neon"})
check("their own database", log.summaries[-1], "Your own database")
outcome, seen, log = deploy("node-server", node("express", "pg"), {})
check("PostgreSQL with no link", log.summaries[-1], "PostgreSQL · add your connection details")
outcome, seen, log = deploy("vite", node("vite"), {})
check("a frontend", (set(log.summaries), "No database needed" in log.lines), ({"No database needed"}, True))
outcome, seen, log = deploy("node-server", node("express", "mysql2"), {}, api_ok=False)
check("couldn't make one", log.summaries, ["MySQL · couldn't create one"])
check("the summary never shows a password", any("pw" in summary for summary in worker.database_summary("MySQL · created for you", ["tables created"])), False)

print("--- several apps: the frontend never hides the backend's line")
sent = []
progress = worker.Progress(1, {})
progress.send = lambda body: sent.append(body.get("database_summary"))
progress.set_database("MySQL · created for you")
progress.set_database("No database needed")
check("only the backend's line is sent", [s for s in sent if s], ["MySQL · created for you"])
progress.set_database("MySQL · created for you")
check("the same line twice is sent once", [s for s in sent if s], ["MySQL · created for you"])

print("--- loading a .sql file with the mysql tool")
port = os.environ.get("TEST_MYSQL_PORT")
if port is None:
    print("skipped: set TEST_MYSQL_PORT to run these against a real MySQL")
else:
    DATABASE = {"DB_HOST": "127.0.0.1", "DB_PORT": port, "DB_USERNAME": "proj_5_abcdef12", "DB_PASSWORD": "pw123456", "DB_DATABASE": "proj_5_abcdef12"}
    real_run = subprocess.run
    commands = []
    def local_run(command, **kwargs):
        commands.append(command)
        # "docker run ... mysql:8 mysql ARGS" -> "mysql ARGS" on this computer
        if command[:2] == ["docker", "run"]:
            command = command[command.index(data_import.MYSQL_CLIENT_IMAGE) + 1:]
        return real_run(command, **kwargs)
    data_import.subprocess.run = local_run
    def sql(text):
        return real_run(["mysql", "-h127.0.0.1", "-P" + port, "-uproj_5_abcdef12", "-ppw123456", "-N", "-B", "proj_5_abcdef12"], input=text, capture_output=True, text=True).stdout.strip()
    sql("SET FOREIGN_KEY_CHECKS=0; DROP TABLE IF EXISTS orders; DROP TABLE IF EXISTS users; DROP TABLE IF EXISTS broken; DROP TABLE IF EXISTS notes;")

    export = make_app({"schema.sql": "-- my app\nCREATE TABLE users (id int primary key, name varchar(20));\nCREATE TABLE orders (id int, user_id int, FOREIGN KEY (user_id) REFERENCES users(id));\nINSERT INTO users VALUES (1, 'a;b'), (2, 'it''s');\nINSERT INTO orders VALUES (1, 1);\n"})
    check("empty database -> imported", data_import.import_with_mysql(DATABASE, os.path.join(export, "schema.sql")), {"status": "imported", "message": ""})
    check("the rows are there, ; inside a value kept", sql("SELECT name FROM users ORDER BY id;"), "a;b\nit's")
    check("again -> has data, left alone", data_import.import_with_mysql(DATABASE, os.path.join(export, "schema.sql"))["status"], "has_data")
    sql("DELETE FROM orders; DELETE FROM users;")
    check("empty tables (made by the app) -> replaced by the export", data_import.import_with_mysql(DATABASE, os.path.join(export, "schema.sql"))["status"], "imported")
    sql("SET FOREIGN_KEY_CHECKS=0; DROP TABLE orders; DROP TABLE users;")
    bad = make_app({"bad.sql": "CREATE TABLE broken (id int);\nINSERT INTO nowhere VALUES (1);\n"})
    answer = data_import.import_with_mysql(DATABASE, os.path.join(bad, "bad.sql"))
    check("a broken export -> failed, with mysql's message", (answer["status"], "nowhere" in answer["message"]), ("failed", True))
    check("and the database is empty again", sql("SHOW TABLES;"), "")
    check("the password is never on the command line", any("pw123456" in " ".join(command) for command in commands), False)

print()
print(str(sum(results)) + "/" + str(len(results)) + " passed")
