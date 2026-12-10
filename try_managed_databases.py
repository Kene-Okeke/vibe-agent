# NEW (managed databases): tests when the worker makes a database or a secret, and the "database" stage.
# Needs no API, no Docker and no AI: those parts are replaced with stand-ins.
import os
import sys
import tempfile
os.environ["API_URL"] = "http://127.0.0.1:1"      # nothing listens here, so a real request can't get through
os.environ["WORKER_TOKEN"] = "test"
from types import SimpleNamespace
import worker
import vibe_agent.builder.database as database
import json
from vibe_agent.generator.planner import LARAVEL_START, php_version_for_lock
from vibe_agent.missing_env import has_database, laravel_connection, database_to_create, should_create_database

results = []
def check(name, got, want):
    ok = got == want; results.append(ok); print(("PASS " if ok else "FAIL ") + name, "->", got)

def make_app(example=None, config=None):
    folder = tempfile.mkdtemp()
    if example is not None:
        with open(os.path.join(folder, ".env.example"), "w") as file: file.write(example)
    if config is not None:
        os.makedirs(os.path.join(folder, "config"))
        with open(os.path.join(folder, "config", "database.php"), "w") as file: file.write(config)
    return folder

print("--- when to make a database")
mysql = make_app("DB_CONNECTION=mysql\nDB_HOST=127.0.0.1\n")
check("Laravel + MySQL, no settings -> yes", should_create_database("laravel", mysql, {}), True)
check("only APP_KEY set -> yes", should_create_database("laravel", mysql, {"APP_KEY": "x"}), True)
check("an empty setting counts as not set -> yes", should_create_database("laravel", mysql, {"DB_HOST": " "}), True)
check("MariaDB -> yes", should_create_database("laravel", make_app("DB_CONNECTION=mariadb"), {}), True)
check("SQLite -> no", should_create_database("laravel", make_app("DB_CONNECTION=sqlite\n# DB_HOST=x"), {}), False)
# CHANGED (managed Postgres): a Laravel app set to pgsql gets a PostgreSQL database
check("PostgreSQL -> yes", should_create_database("laravel", make_app("DB_CONNECTION=pgsql"), {}), True)
check("PostgreSQL -> a PostgreSQL one", database_to_create("laravel", make_app("DB_CONNECTION=pgsql"), {}), "postgres")
check("MySQL -> a MySQL one", database_to_create("laravel", make_app("DB_CONNECTION=mysql"), {}), "mysql")
check("SQL Server -> no", database_to_create("laravel", make_app("DB_CONNECTION=sqlsrv"), {}), None)
check("no files to go by -> no", should_create_database("laravel", make_app(), {}), False)
check("config/database.php says mysql -> yes", should_create_database("laravel", make_app(config="'default' => env('DB_CONNECTION', 'mysql'),"), {}), True)
check("config/database.php says sqlite -> no", should_create_database("laravel", make_app(config="'default' => env('DB_CONNECTION', 'sqlite'),"), {}), False)
check(".env.example comes before config", laravel_connection(make_app("DB_CONNECTION=sqlite", "'default' => env('DB_CONNECTION', 'mysql'),")), "sqlite")
for name in ["DATABASE_URL", "DB_URL", "DB_HOST", "DB_PASSWORD", "DB_CONNECTION"]:
    check("the user set " + name + " -> no", should_create_database("laravel", mysql, {name: "something"}), False)
check("not Laravel -> no", should_create_database("node-server", mysql, {}), False)
check("has_database: none / sqlite / url / mysql",
      [has_database({}), has_database({"DB_CONNECTION": "sqlite", "DB_HOST": "x"}), has_database({"DATABASE_URL": "x"}), has_database({"DB_CONNECTION": "mysql"})],
      [False, False, True, True])

print("--- PHP version")
def lock(*rules, dev=()):
    return json.dumps({"packages": [{"require": {"php": r}} for r in rules], "packages-dev": [{"require": {"php": r}} for r in dev]})
for name, version, text, want in [
    ("a package needs 8.4.1 -> 8.4", "8.3", lock("^8.2", ">=8.4.1"), "8.4"),
    ("nothing needs newer -> no change", "8.3", lock("^8.2", "^7.2.5 || ^8.0"), "8.3"),
    ("| means or", "8.2", lock("^8.2|^8.3|^8.4|^8.5"), "8.2"),
    ("an upper limit doesn't count", "8.2", lock(">=8.1 <8.5", "<8.6 >=8.2"), "8.2"),
    ("never moves down", "8.4", lock("^8.1"), "8.4"),
    ("dev packages don't count", "8.3", lock("^8.2", dev=[">=8.4"]), "8.3"),
    ("needs newer than we run -> no change", "8.3", lock(">=8.9"), "8.3"),
    ("broken lock file -> no change", "8.3", "not json", "8.3"),
    ("empty lock file -> no change", "8.3", "[]", "8.3"),
]:
    check(name, php_version_for_lock(version, text), want)

print("--- migrations")
check("the start command doesn't migrate any more", "migrate" in LARAVEL_START, False)
PASSWORD = "abc3308def456"
ENV = {"SHORT": "3308", "DB_PORT": "3308", "DB_PASSWORD": PASSWORD, "DB_HOST": "db.example.com", "DB_CONNECTION": "mysql",
       "DATABASE_URL": "mysql://u:" + PASSWORD + "@db.example.com:3308/d"}
sent = []
real_post = worker.post
worker.post = lambda path, body: (sent.append((path, body)), (204, None))[1]
real_stream = database.build_image_streaming
commands = []
def fake_docker(ok, lines):
    def stream(command, folder, timeout, on_line):
        commands.append(command)
        for line in lines: on_line(line)
        return {"ok": ok, "logs": "\n".join(lines)}
    return stream

progress = worker.Progress(1, ENV); progress.set_stage("database")
database.build_image_streaming = fake_docker(True, ["2026_create_products ... DONE", "using " + ENV["DATABASE_URL"] + " pw " + PASSWORD])
check("it works -> ok", worker.set_up_database("laravel", "box", ENV, progress)["ok"], True)
check("runs migrate --force inside the app", commands[-1][:2] + commands[-1][4:9], ["docker", "exec", "box", "php", "artisan", "migrate", "--force"])
database.build_image_streaming = fake_docker(False, ["SQLSTATE error, password " + PASSWORD])
check("it fails -> not ok", worker.set_up_database("laravel", "box", ENV, progress)["ok"], False)
progress.flush()
check("output is sent as the database stage", {line["stage"] for _, body in sent for line in body.get("lines", [])}, {"database"})
check("no password, or part of one, in what was sent", any(part in str(sent) for part in [PASSWORD, "def456"]), False)
database.build_image_streaming = lambda command, folder, timeout, on_line: {"ok": False, "logs": "Build took longer than 300 seconds"}
check("a timeout says Migrations, not Build", database.run_laravel_migrations("box", lambda line: None)["logs"], "Migrations took longer than 300 seconds")
database.build_image_streaming = real_stream
lines = []
check("streams a real command's output", (real_stream(["sh", "-c", "echo one; echo two"], None, 10, lines.append)["ok"], lines), (True, ["one", "two"]))
check("a real failure is reported", real_stream(["sh", "-c", "exit 3"], None, 10, lines.append)["ok"], False)

check("the database type stays readable", worker.redact("pdo_mysql on 3308", {"DB_CONNECTION": "mysql", "DB_PORT": "3308"}), "pdo_mysql on 3308")

print("--- whole deploys (Docker and the API replaced)")
class Log:
    # stands in for Progress, and remembers what it was given
    def __init__(self): self.stages = []; self.lines = []; self.summaries = []
    def set_stage(self, stage): self.stages.append(stage)
    def set_database(self, summary): self.summaries.append(summary)
    def log(self, text, level=None): self.lines.append(text)
    def flush(self): pass

MANAGED = {"DATABASE_URL": "mysql://x", "DB_URL": "mysql://x", "DB_CONNECTION": "mysql", "DB_HOST": "h", "DB_PORT": "3308", "DB_DATABASE": "d", "DB_USERNAME": "u", "DB_PASSWORD": "secret-pass"}
def deploy(framework, folder, env, runs=None, migrate_ok=True, alive=True, api_ok=True):
    seen = SimpleNamespace(calls=[], envs=[], removed=[], migrated=0)
    made = {}
    def post(path, body):
        seen.calls.append((path, body))
        if not api_ok: return 503, None
        if path.endswith("/database"): return 200, {"created": True, "env": MANAGED}
        if path.endswith("/ensure-secrets"):
            new = [n for n in body["names"] if n in ("APP_KEY", "SECRET_KEY", "JWT_SECRET") and n not in made and n not in env]
            made.update({n: "generated-" + n for n in new})
            return 200, {"generated": new, "env": {n: made[n] for n in body["names"] if n in made}}
        return 204, None
    answers = list(runs or [{"ok": True}])
    def run(tag, port, runtime_env):
        seen.envs.append(dict(runtime_env))
        answer = answers.pop(0)
        return {"url": "http://x", "container_id": "box", "logs": "", **answer}
    def migrate(container_id, on_line):
        seen.migrated += 1; return {"ok": migrate_ok, "logs": "migration output"}
    worker.post = post; worker.run = run; worker.run_laravel_migrations = migrate
    worker.generate = lambda manifest, app_folder: {"error": None, "dockerfile": "FROM x", "dockerignore": "", "port": 80, "build_args": {}, "runtime_env": {}, "plan": SimpleNamespace(framework=framework)}
    worker.build = lambda *args, **kwargs: {"ok": True, "logs": "built"}
    worker.is_running = lambda container_id: alive
    worker.container_logs = lambda container_id: "app crash output"
    worker.remove_container = seen.removed.append
    log = Log()
    outcome = worker.deploy_one_app(folder, SimpleNamespace(folder=""), "tag", env, lambda text: None, log, 5)
    return outcome, seen, log

outcome, seen, log = deploy("laravel", mysql, {})
check("plain Laravel deploys with nothing asked", (outcome["success"], outcome.get("missing_env")), (True, None))
check("it starts with APP_KEY and the database settings", "APP_KEY" in seen.envs[0] and all(seen.envs[0][n] == v for n, v in MANAGED.items()), True)
check("stages are in order", log.stages, ["build", "start", "database"])
check("migrates once", seen.migrated, 1)
check("the page says what we made", [t for t in log.lines if "for you" in t], ["Generated APP_KEY for you", "Creating a MySQL database for you", "Created a database for you"])
check("the database step says what happened", log.summaries, ["MySQL · created for you", "MySQL · created for you · tables created"])
check("but never the values", any(v in " ".join(log.lines) for v in ["secret-pass", "generated-APP_KEY", "mysql://x"]), False)

outcome, seen, log = deploy("laravel", make_app("DB_CONNECTION=sqlite"), {})
check("SQLite: no database, no migrations", (outcome["success"], any(p.endswith("/database") for p, _ in seen.calls), seen.migrated, "No database to set up" in log.lines), (True, False, 0, True))

own = {"APP_KEY": "mine", "DB_CONNECTION": "mysql", "DB_HOST": "h", "DB_DATABASE": "d", "DB_USERNAME": "u", "DB_PASSWORD": "p"}
outcome, seen, log = deploy("laravel", mysql, dict(own))
check("their own database: used as it is, and migrated", (any(p.endswith("/database") for p, _ in seen.calls), seen.envs[0] == own, seen.migrated), (False, True, 1))

outcome, seen, log = deploy("laravel", mysql, {}, migrate_ok=False)
check("migrations fail -> clear reason", (outcome["success"], outcome["reason"]), (False, "Your database migrations failed. See the output below."))
check("and its container is removed", seen.removed, ["box"])
outcome, seen, log = deploy("laravel", mysql, {}, migrate_ok=False, alive=False)
check("if the app stopped, we say that instead", outcome["reason"], worker.CRASHED_REASON)

outcome, seen, log = deploy("laravel", mysql, {}, api_ok=False)
check("can't make a database -> we ask for it", (outcome["success"], "DB_HOST" in outcome["missing_env"]), (False, True))

crash = {"ok": False, "logs": "os.environ KeyError: 'SECRET_KEY'"}
outcome, seen, log = deploy("flask", make_app(), {}, runs=[crash, {"ok": True}])
check("missing SECRET_KEY -> made, and started again", (outcome["success"], len(seen.envs), seen.envs[1].get("SECRET_KEY")), (True, 2, "generated-SECRET_KEY"))
check("and the log says so", "Generated SECRET_KEY for you" in log.lines, True)
outcome, seen, log = deploy("flask", make_app(), {}, runs=[crash, crash])
check("still failing -> stops after one retry", (outcome["success"], len(seen.envs)), (False, 2))
outcome, seen, log = deploy("flask", make_app(), {}, runs=[{"ok": False, "logs": "os.environ KeyError: 'STRIPE_SECRET_KEY'"}])
check("a secret we can't make -> we ask for it", (outcome["missing_env"], len(seen.envs)), (["STRIPE_SECRET_KEY"], 1))

outcome, seen, log = deploy("vite", make_app(), {})
check("not Laravel, no database: passes straight through", (outcome["success"], log.stages, "No database to set up" in log.lines, seen.calls), (True, ["build", "start", "database"], True, []))
outcome, seen, log = deploy("fastapi", make_app(), {"DATABASE_URL": "postgres://x"})
check("not Laravel, with a database: ready, and carries on", (outcome["success"], seen.migrated, "Your database is ready" in log.lines), (True, 0, True))

print("--- next steps")
check("only database settings", worker.missing_env_steps(["DB_HOST", "DB_PASSWORD"]), ["Click Create a database for me", "Or use your own database"])
check("database settings and others", len(worker.missing_env_steps(["DB_HOST", "STRIPE_SECRET_KEY"])), 3)
check("no database settings", worker.missing_env_steps(["STRIPE_SECRET_KEY"])[0], "Click Add missing variables and paste each value")

worker.post = real_post
check("the API can't be reached -> None, no crash", worker.ask_api("/x", {}), None)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
