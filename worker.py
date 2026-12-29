import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
import shutil

from dotenv import load_dotenv

from vibe_agent.builder.builder import build, run,unpack_upload
from vibe_agent.inspector.inspector import inspect
from vibe_agent.manifest import Manifest
from vibe_agent.generator.planner import make_build_plan, php_version_for_lock
from vibe_agent.generator.render import render_dockerfile, render_dockerignore
from vibe_agent.fixer.loop import fix_and_rebuild
from vibe_agent.builder.builder import find_build_folder
from vibe_agent.builder.builder import container_logs, is_running, remove_container
from vibe_agent.builder.builder import finish_one_request
from vibe_agent.builder.data_import import find_database_export, import_into_laravel, import_with_mysql, import_with_psql, is_managed_database
from vibe_agent.builder.database import run_app_migrations, run_laravel_migrations
from vibe_agent.app_database import app_database, database_evidence, has_own_database_settings, migration_command, runtime_names
from vibe_agent.builder.routes import publish
from vibe_agent.connect import SKIP_FOLDERS, SOURCE_ENDINGS, add_api_proxy, find_api_variable, find_pair
from vibe_agent.fixer.propose import apply_approved_fixes, find_early_output, propose_code_fix, to_proposal
from vibe_agent.generator.planner import detect_framework, is_angular, is_react_router, is_remix
from vibe_agent.missing_env import missing_before_build, missing_from_crash, read_env_example, local_address_warnings
from vibe_agent.missing_env import DATABASE_SETTING_NAMES, database_to_create, has_database, laravel_connection
from vibe_agent.script_check import looks_like_script   # NEW (script check)
from vibe_agent.llm import ask_llm, has_llm

load_dotenv()
API_URL = os.environ["API_URL"]
WORKER_TOKEN = os.environ["WORKER_TOKEN"]

POLL_SECONDS = 5
HEARTBEAT_SECONDS = 20
MAX_LOG_CHARACTERS = 10000


def post(path: str, body: dict) -> tuple[int, dict | None]:
    request = urllib.request.Request(
        API_URL + path,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + WORKER_TOKEN},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            text = response.read()
            if text:
                return response.status, json.loads(text)
            return response.status, None
    except urllib.error.HTTPError as error:
        return error.code, None


def keep_alive(worker_id: str, job_id: int) -> threading.Event:
    stop = threading.Event()

    def beat():
        while not stop.wait(HEARTBEAT_SECONDS):
            status, body = post("/internal/jobs/" + str(job_id) + "/heartbeat", {"worker_id": worker_id})
            if status != 200:
                print(worker_id, "heartbeat failed for job", job_id, "->", status)

    threading.Thread(target=beat, daemon=True).start()
    return stop


def set_step(worker_id: str, job_id: int, step: str) -> None:
    # tells the API what to show the user right now. it goes through the heartbeat, which also extends the lease
    status, body = post("/internal/jobs/" + str(job_id) + "/heartbeat", {"worker_id": worker_id, "step": step})
    if status != 200:
        print(worker_id, "could not set step for job", job_id, "->", status)


class Progress:
    """Live progress for the Deployment page: the current stage and the build output, line by line.
    Lines are buffered and sent at most about once a second, plus whenever the stage changes.
    Best-effort: a failed report never fails the build."""

    def __init__(self, deployment_id: int, env: dict[str, str]):
        self.path = "/internal/deployments/" + str(deployment_id) + "/progress"
        self.env = env
        self.stage = None
        self.buffer = []
        self.last_sent = 0.0

    def set_stage(self, stage: str) -> None:
        # stage keys are shared with the frontend: queued, source, build, start, database, ready
        if stage == self.stage:
            return
        self.flush()
        self.stage = stage
        self.send({"stage": stage, "lines": []})

    def log(self, text: str, level: str | None = None) -> None:
        if not text.strip():
            return                      # docker prints blank lines between steps
        if level is None:
            level = line_level(text)
        self.buffer.append({"stage": self.stage, "level": level, "text": redact(text, self.env)})
        if len(self.buffer) >= 400 or time.time() - self.last_sent > 1:
            self.flush()

    # NEW (database summary): one short line for the "Setting up database" step, e.g. "MySQL · created for you"
    # In a ZIP with several apps, "No database needed" for the frontend never hides the backend's line
    def set_database(self, summary: str) -> None:
        if summary == NO_DATABASE_SUMMARY and getattr(self, "database_shown", False):
            return
        if summary == getattr(self, "database_last", None):
            return                      # already on the page
        self.database_last = summary
        self.database_shown = summary != NO_DATABASE_SUMMARY
        self.flush()
        self.send({"database_summary": redact(summary, self.env)[:120]})

    def flush(self) -> None:
        if self.buffer:
            lines, self.buffer = self.buffer, []
            self.send({"lines": lines})

    def send(self, body: dict) -> None:
        self.last_sent = time.time()
        try:
            status, _ = post(self.path, body)
            if status != 204:
                print("   progress report refused:", status)
        except Exception as error:
            print("   progress report failed:", error)


def line_level(text: str) -> str:
    lowered = text.lower()
    if "warn" in lowered:               # "WARNING: ... SSLError" is a warning, not an error
        return "warn"
    if "error" in lowered or "failed" in lowered:
        return "error"
    return "info"


# plain-words reasons the user sees when a build fails. None = the API shows its general message
UNSUPPORTED_REASON = "We can't deploy this kind of project yet. We support React, Vite, static sites, Node, FastAPI and Flask."
NO_APP_REASON = "We couldn't find an app in this ZIP. Make sure it contains your project files, like package.json or index.html."
CRASHED_REASON = "Your app started but stopped right away. Check that it runs on your computer first."
NO_ANSWER_REASON = "Your app started but didn't answer on port {port}. Check that it listens on 0.0.0.0 and that port."
TOO_MANY_FILES_REASON = "Your ZIP has more than 2000 files. Zip only your project's own files and try again."
MISSING_ENV_REASON = "Your app needs settings it doesn't have yet: {names}. Add them and deploy again."
TOO_BIG_REASON = "Your ZIP is over 200 MB when unzipped. Remove large files like videos or datasets and try again."
# NEW (download errors): a package server or the network let us down while building
DOWNLOAD_REASON = "A download failed while we were building your app. This is on our side, not your code. Click Retry deployment."
DOWNLOAD_STEPS = ["Click Retry deployment", "Still failing? Wait a few minutes and retry"]
# NEW (script check): every app in the ZIP turned out to be a script that runs once, not a website
ONLY_SCRIPTS_STEPS = ["Check your ZIP has the website or API you want online", "Upload the new ZIP"]

# auto-fix: when a build fails, Kene's fix loop asks the LLM what went wrong and rebuilds (up to 3 times).
# AUTO_FIX=off turns it off. It also needs GEMINI_API_KEY or ANTHROPIC_API_KEY in .env (Gemini is tried first, then Claude).
# On its own it only changes our build settings (commands, port, versions). A change to the user's code is
# shown to them first, and only made (in the unpacked copy, never their ZIP) after they approve it.
AUTO_FIX = os.getenv("AUTO_FIX", "on") == "on"


# NEW (managed databases): the database type and port aren't secret. Hiding a common word like "mysql"
# everywhere made the logs unreadable ("pdo_mysql" became "pdo_●●●● redacted")
NOT_SECRET_NAMES = {"DB_CONNECTION", "DB_PORT"}


def redact(text: str, env: dict[str, str]) -> str:
    # same rule as the API: hide every user value (4+ characters) before it leaves the worker
    # CHANGED (managed databases): longest first. Hiding a short value first could
    # split a password that contains it, and leave the rest of the password showing
    values = [value for name, value in env.items() if name not in NOT_SECRET_NAMES]
    for value in sorted(values, key=len, reverse=True):
        if len(value) >= 4:
            text = text.replace(value, "●●●● redacted")
    return text


def can_auto_fix(unpacked: str, manifest: Manifest) -> bool:
    if not AUTO_FIX or not has_llm():     # CHANGED (Claude fallback): either key
        return False
    # the fix loop reads files relative to the folder it builds in,
    # so only use it when the app builds in its own folder (not from a workspace root)
    app_folder = os.path.normpath(os.path.join(unpacked, manifest.folder))
    return os.path.normpath(find_build_folder(unpacked, manifest)) == app_folder


# NEW (script check): the LLM is asked only when auto-fix is on and there is a key
def can_ask_llm() -> bool:
    return AUTO_FIX and has_llm()     # CHANGED (Claude fallback): either key


def approve_code_fix(fix) -> bool:
    # never during a build: the user is asked on the Deployment page, and approving starts a new deployment
    return False


# NEW: variables the browser code reads, so they must be there when the app is built:
# VITE_ for Vite apps, NEXT_PUBLIC_ for Next.js. Both are public by design
BROWSER_PREFIXES = ("VITE_", "NEXT_PUBLIC_")

# what the user can do about each failure: 1 to 3 short steps, shown under "Suggested next steps"
UNSUPPORTED_STEPS = ["Check your app is React, Vite, static, Node, FastAPI or Flask", "Upload the ZIP again"]
NO_APP_STEPS = ["Open your ZIP and check your project files are inside", "Upload the ZIP again"]
CRASHED_STEPS = ["Run your app on your computer to check it starts", "Upload the fixed ZIP"]
NO_ANSWER_STEPS = ["Check the output for errors or a slow startup", "Make your app listen on 0.0.0.0, not localhost", "Upload the fixed ZIP"]
TOO_MANY_FILES_STEPS = ["Delete node_modules and other build folders", "Zip only your project's own files", "Upload the new ZIP"]
TOO_BIG_STEPS = ["Remove videos, datasets and other large files", "Upload the new ZIP"]
# NEW (non-Laravel databases): what an app written for a database we can't make needs instead
# CHANGED (managed Postgres): we make PostgreSQL databases now, except for apps that can only talk to Neon
OTHER_DATABASES = {
    "postgres": "Your app uses Neon's own driver, which only works with a Neon database. Add DATABASE_URL from your Neon project.",
    "mongodb": "Your app uses MongoDB. We can't create MongoDB databases, so add your connection link (for example from MongoDB Atlas) as the variable your app reads.",
}

# NEW (database summary): plain names for the database types
DATABASE_NAMES = {"mysql": "MySQL", "mariadb": "MySQL", "postgres": "PostgreSQL", "pgsql": "PostgreSQL",
                  "mongodb": "MongoDB", "sqlsrv": "SQL Server", "sqlite": "SQLite"}


# NEW (database summary): before the build, say what we found and what we're doing about it.
# Returns the start of the step's summary line ("MySQL · created for you"), or None when the app needs no database
def check_database(framework: str, app_folder: str, env: dict[str, str], progress: Progress, project_id: int | None) -> str | None:
    progress.log("Checking whether your app needs a database")
    if framework == "laravel":
        engine, evidence = laravel_connection(app_folder), "your Laravel settings"
    else:
        engine, evidence = database_evidence(framework, app_folder)
    name = DATABASE_NAMES.get(engine or "", "Database")

    # CHANGED (managed Postgres): MySQL or PostgreSQL, whichever the app is written for
    wanted = database_to_create(framework, app_folder, env)
    if wanted is not None:
        progress.log("Your app uses " + name + " (found in " + evidence + ")" if engine and engine != "sqlite" else "Your app needs a database")
        progress.log("Creating a " + DATABASE_NAMES[wanted] + " database for you")
        made = create_database(project_id, env, progress, wanted)
        if made is None:
            return DATABASE_NAMES[wanted] + " · couldn't create one"
        return DATABASE_NAMES[made] + " · created for you"
    if is_managed_database(env):
        progress.log("Using the database we made for you", "success")
        return managed_database_name(env) + " · made by vibe-deploy"
    if has_database(env) or has_own_database_settings(env):
        progress.log("Using your own database")
        return "Your own database"
    if engine in OTHER_DATABASES or engine == "sqlsrv":
        progress.log("Your app uses " + name + " (found in " + evidence + ")")
        return name + " · add your connection details"
    if engine == "sqlite":
        progress.log("Your app keeps its data in a SQLite file inside the app")
        return "SQLite file inside your app"
    progress.log("No database needed")
    return None


# NEW (managed Postgres): "PostgreSQL" or "MySQL", for a database we made
def managed_database_name(env: dict[str, str]) -> str:
    return "PostgreSQL" if env.get("DB_CONNECTION", "").strip().lower() == "pgsql" else "MySQL"


# NEW (database summary): "MySQL · created for you" + ["data loaded from schema.sql", "tables created"]
NO_DATABASE_SUMMARY = "No database needed"


def database_summary(start: str | None, notes: list[str]) -> str:
    if start is None:
        return NO_DATABASE_SUMMARY
    return " · ".join([start] + notes)


# NEW (managed databases): what the user sees when their tables couldn't be created
MIGRATION_REASON = "Your database migrations failed. See the output below."
MIGRATION_STEPS = ["Read the red lines in the output", "Fix the migration and upload a new ZIP"]
# the app answers, but every page is broken (see find_early_output)
EARLY_OUTPUT_REASON = "Your app started, but its pages don't work: {file} (line {line}) prints something before Laravel can answer."
FIX_FAILED_REASON = "We couldn't apply the change you approved, because it no longer matches your code."
FIX_FAILED_STEPS = ["Make the change in your own project", "Upload the new ZIP"]
# our side, not the user's code: the address still points at the version that was live before
ADDRESS_REASON = "Your app built and started, but we couldn't connect it to its web address. This is on our side, not your code."
ADDRESS_STEPS = ["Click Retry deployment"]
MAX_STEPS = 3
MAX_STEP_CHARACTERS = 70


def short_steps(steps: list[str]) -> list[str]:
    # the page has little room: at most 3 steps, each one line
    result = []
    for text in steps[:MAX_STEPS]:
        if len(text) > MAX_STEP_CHARACTERS:
            text = text[:MAX_STEP_CHARACTERS - 1].rstrip() + "…"
        result.append(text)
    return result


# NEW (download errors): what the tools print when a download is what stopped the build. Only messages that can't
# come from the user's own code: an app that can't reach its own API while building is not "on our side"
DOWNLOAD_ERRORS = re.compile("|".join([
    r"\bE: Failed to fetch ",                                                    # Debian packages (apt)
    r"npm (?:error|ERR!) code (?:ECONNRESET|ETIMEDOUT|EAI_AGAIN|ENOTFOUND|ERR_SOCKET_TIMEOUT)\b",
    r"curl error \d+ while downloading https://(?:repo\.packagist\.org|api\.github\.com|codeload\.github\.com)",   # composer
    r"ERROR: Could not install packages due to an OSError: HTTPSConnectionPool",   # pip
    # Docker's own images. "not found" is left out: that is a wrong version, which auto-fix can correct
    r"failed to solve: .*(?:TLS handshake timeout|i/o timeout|connection reset by peer|no such host|toomanyrequests)",
]))


def download_failed(logs: str) -> bool:
    # only the step that failed counts: Docker repeats its last lines after "------" and " > [step".
    # A download that failed earlier, was tried again and worked, didn't stop the build
    start = logs.rfind("------\n > [")
    if start == -1:
        return DOWNLOAD_ERRORS.search("\n".join(logs.splitlines()[-30:])) is not None
    return DOWNLOAD_ERRORS.search(logs[start:]) is not None


def explain(logs: str) -> tuple[str | None, list[str]]:
    # a plain reason and next steps for build errors we recognise. (None, []) when we don't know
    if 'Missing script: "build"' in logs:
        return ("We couldn't find how to build your app. Your package.json needs a \"build\" script.",
                ['Add a "build" script to package.json', "Upload the new ZIP"])
    match = re.search(r'(?:Could not resolve|failed to resolve import) "([^"]+)"', logs) or re.search(r"Cannot find module '([^']+)'", logs)
    if match:
        name = match.group(1)
        return ("A file your code imports is missing: " + name + ". Check the file name matches exactly, including capital letters.",
                short_steps(["Check " + name + " exists, with the same capital letters", "Upload the fixed ZIP"]))
    match = re.search(r"ModuleNotFoundError: No module named '([^']+)'", logs)
    if match:
        name = match.group(1)
        return ("Your app uses the Python package " + name + ", but it isn't in requirements.txt.",
                short_steps(["Add " + name + " to requirements.txt", "Upload the new ZIP"]))
    if "ERESOLVE" in logs:
        return ("Your app's packages don't work together. Run npm install on your computer, then upload again.",
                ["Run npm install on your computer", "Fix any errors it shows", "Upload the new ZIP"])
    if logs.startswith("Build took longer than"):
        return ("Your app took too long to build. Try removing unused packages and upload again.",
                ["Remove packages your app doesn't use", "Upload the new ZIP"])
    return None, []


def missing_env_steps(names: list[str]) -> list[str]:
    # CHANGED (managed databases): we can make the database now, so there's no need to go elsewhere
    database_names = [name for name in names if name in DATABASE_SETTING_NAMES]
    if database_names and len(database_names) == len(names):
        return ["Click Create a database for me", "Or use your own database"]
    if database_names:
        return ["Choose a database option", "Fill in the other values", "Click Save and redeploy"]
    return short_steps(["Click Add missing variables and paste each value", "Click Save and redeploy"])


def add_build_args(dockerfile: str, names: list[str]) -> str:
    # a --build-arg only reaches the build if the Dockerfile declares it with ARG,
    # so declare every user variable after each FROM line (each build stage)
    if not names:
        return dockerfile
    lines = []
    for line in dockerfile.splitlines():
        lines.append(line)
        if line.strip().upper().startswith("FROM "):
            for name in names:
                lines.append("ARG " + name)
    return "\n".join(lines) + "\n"


# CHANGED (managed databases): app_folder is new. It is where composer.lock is, to choose the right PHP version
def generate(manifest: Manifest, app_folder: str | None = None) -> dict:
    # 1. decide how to build it (rules, plus the LLM if something was unknown)
    try:
        plan = make_build_plan(manifest)
    except ValueError as error:
        return {
            "dockerfile": None,
            "dockerignore": None,             
            "port": None,
            "build_args": {},
            "runtime_env": {},
            "warnings": [],
            "error": str(error),
        }

    # CHANGED (managed databases): use a newer PHP if the app's exact packages need it
    if plan.framework == "laravel" and app_folder is not None:
        lock_path = os.path.join(app_folder, "composer.lock")
        if os.path.isfile(lock_path):
            with open(lock_path, errors="replace") as file:
                plan.runtime_version = php_version_for_lock(plan.runtime_version, file.read())

       # 2. write the Dockerfile from that plan
    dockerfile = render_dockerfile(plan)

    # 3. tell the user if the LLM guessed anything
    warnings = []
    if plan.confidence != "high":
        warnings.append("Some build settings were detected by AI. Check them if the deploy fails.")

    # 4. hand everything to the builder, in the shape deploy() expects
    return {
        "dockerfile": dockerfile,
        "dockerignore": render_dockerignore(plan),  
        "port": plan.port,
        "build_args": {},
        "runtime_env": {},
        "warnings": warnings,
        "error": None,
        "plan": plan,
    }



def claim(worker_id: str ) -> dict | None:
    status, job= post("/internal/jobs/claim",{"worker_id": worker_id})
    if status == 200:
        return job
    if status != 204:
        print(worker_id, "claim failed:", status)
def finish(worker_id: str, job_id: int, outcome: dict) -> None:
    body = {
        "worker_id": worker_id,
        "success": outcome["success"],
        "url": outcome["url"],
        "logs": outcome["logs"][-MAX_LOG_CHARACTERS:],
        "reason": outcome.get("reason"),
        "missing_env": outcome.get("missing_env", []),
        "next_steps": outcome.get("next_steps", []),
        "proposed_fix": outcome.get("proposed_fix"),
        "ai_fixed": outcome.get("ai_fixed", False),                           # NEW (credits): the AI's fix made it work
        "ai_fix_needs_credits": outcome.get("ai_fix_needs_credits", False),   # NEW (credits): the AI wasn't asked
        "services": [],
    }
    for service in outcome["services"]:
        body["services"].append({
            "folder": service["folder"],
            "success": service["success"],
            "url": service["url"],
            "logs": service["logs"][-MAX_LOG_CHARACTERS:],
            "container_id": service.get("container_id"),
        })
    status, result = post("/internal/jobs/" + str(job_id) + "/finish", body)
    print(worker_id, "finished job", job_id, "->", status, result)

def first_line(text: str) -> str:
    lines = text.strip().splitlines()
    if not lines:
        return "(no output)"
    return lines[0]


def last_line(text: str) -> str:
    lines = text.strip().splitlines()
    if not lines:
        return "(no output)"
    return lines[-1]


def missing_env_failure(manifest: Manifest, names: list[str], logs: str) -> dict:
    # the one failure the Deployment page can fix on the spot: it shows a small form for these names
    reason = MISSING_ENV_REASON.format(names=", ".join(names))
    print("   missing variables:", names)
    return {"folder": manifest.folder, "success": False, "url": None, "logs": logs, "reason": reason, "missing_env": names, "next_steps": missing_env_steps(names)}


# NEW (managed databases): asks the API for this project's secrets or database. Returns None if it can't help.
# The answer holds real values, so it is never printed
def ask_api(path: str, body: dict) -> dict | None:
    try:
        status, answer = post(path, body)
    except Exception as error:
        print("   request failed:", path, type(error).__name__)
        return None
    if status != 200:
        print("   request refused:", path, status)
        return None
    return answer


# NEW (generated secrets): makes the listed secrets we know how to make, and adds them to env.
# env is the same dict Progress hides values from, so they are hidden in the logs straight away.
# Returns the names the app didn't have before
def ensure_secrets(project_id: int | None, names: list[str], env: dict[str, str], progress: Progress) -> list[str]:
    if project_id is None or not names:
        return []
    answer = ask_api("/internal/projects/" + str(project_id) + "/ensure-secrets", {"names": names})
    if answer is None:
        return []
    added = []
    for name, value in answer["env"].items():
        if env.get(name) != value:
            added.append(name)
        env[name] = value
    for name in answer["generated"]:
        progress.log("Generated " + name + " for you", "success")
    return added


# NEW (managed databases): makes this project's database and adds its settings to env (hidden in logs, as above)
# CHANGED (managed Postgres): engine says which kind. Returns the kind the project has ("mysql" or "postgres"),
# or None if it couldn't make one
def create_database(project_id: int | None, env: dict[str, str], progress: Progress, engine: str = "mysql") -> str | None:
    answer = None
    if project_id is not None:
        answer = ask_api("/internal/projects/" + str(project_id) + "/database", {"engine": engine})
    if answer is None:
        progress.log("We couldn't create a database automatically.", "warn")
        return None
    env.update(answer["env"])
    progress.log("Created a database for you" if answer["created"] else "Using the database we made for you", "success")
    # an older API doesn't say, and only makes MySQL
    made = answer.get("engine", "mysql")
    if made != engine:
        progress.log("This project already has a " + DATABASE_NAMES[made] + " database, but your app is written for "
                     + DATABASE_NAMES[engine] + ". It may not connect.", "warn")
    return made


# NEW (managed databases): the "database" stage. Creates the app's tables
# CHANGED (database summary): notes collects what happened ("tables created"...), for the step's summary line
def set_up_database(framework: str, container_id: str, env: dict[str, str], progress: Progress, app_folder: str | None = None,
                    notes: list[str] | None = None) -> dict:
    notes = notes if notes is not None else []
    if not has_database(env):
        progress.log("No database to set up")
        return {"ok": True, "logs": ""}
    if framework != "laravel":
        return set_up_other_database(framework, container_id, env, progress, app_folder, notes)
    import_data_export(container_id, env, progress, app_folder, notes=notes)
    progress.log("Creating your app's tables")
    result = run_laravel_migrations(container_id, progress.log)
    notes.append("tables created" if result["ok"] else "tables failed")
    return result


# NEW (non-Laravel databases): Node and Python apps. An app with a migration tool (Prisma, Alembic, Flask-Migrate)
# makes its own tables with it. Any other app gets its .sql file loaded, if the ZIP has one and the database is ours
def set_up_other_database(framework: str, container_id: str, env: dict[str, str], progress: Progress, app_folder: str | None,
                          notes: list[str] | None = None) -> dict:
    notes = notes if notes is not None else []
    command = migration_command(framework, app_folder) if app_folder else None
    if command is None:
        if app_folder is not None and is_managed_database(env) and find_database_export(app_folder) is not None:
            import_data_export(container_id, env, progress, app_folder, framework, notes)
        else:
            progress.log("Your database is ready")
        return {"ok": True, "logs": ""}
    progress.log("Creating your app's tables (" + " ".join(command[-3:] if command[0] == "npx" else command) + ")")
    result = run_app_migrations(container_id, command, progress.log)
    # the tool isn't in the app (for example Prisma only on the developer's computer): carry on without it
    if not result["ok"] and re.search(r"could not determine executable|executable file not found|command not found", result["logs"]):
        progress.log("We couldn't run " + command[0 if command[0] != "npx" else 2] + " in your app, so its tables weren't created automatically.", "warn")
        return {"ok": True, "logs": result["logs"]}
    notes.append("tables created" if result["ok"] else "tables failed")
    return result


# a database we created starts empty, but the app's pages may expect data (categories, products...).
# If the ZIP has a .sql export, load it once, before the migrations. A database with data is never touched
def import_data_export(container_id: str, env: dict[str, str], progress: Progress, app_folder: str | None, framework: str = "laravel",
                       notes: list[str] | None = None) -> None:
    notes = notes if notes is not None else []
    if app_folder is None or not is_managed_database(env):
        return
    export_path = find_database_export(app_folder)
    if export_path is None:
        return
    name = os.path.relpath(export_path, app_folder)
    progress.log("Found your data export " + name)
    # CHANGED (non-Laravel databases): other apps go through the mysql tool, not Laravel's own connection
    # CHANGED (managed Postgres): a PostgreSQL database goes through psql, for every app
    if managed_database_name(env) == "PostgreSQL":
        answer = import_with_psql(env, export_path)
    elif framework == "laravel":
        answer = import_into_laravel(container_id, export_path)
    else:
        answer = import_with_mysql(env, export_path)
    if answer["status"] == "imported":
        progress.log("Loaded your data from " + name, "success")
        notes.append("data loaded from " + os.path.basename(name))
    elif answer["status"] == "has_data":
        progress.log("Your database already has data, so " + name + " wasn't loaded")
    else:
        progress.log("We couldn't load " + name + ": " + answer["message"] + ". Your app will start with an empty database.", "warn")


# the app is running: do its pages work? None = yes, as far as we can tell.
# otherwise the failed result, with a code change to ask the user about when the LLM finds one
# NEW (credits): ai_fix_allowed is False when the account can't pay for an AI fix
def check_pages(unpacked: str, manifest: Manifest, plan, run_result: dict, env: dict[str, str], step, progress: Progress,
                ai_fix_allowed: bool = True) -> dict | None:
    if plan.framework != "laravel":
        return None
    finish_one_request(run_result["url"])
    logs = container_logs(run_result["container_id"])
    found = find_early_output(logs)
    if found is None:
        return None

    remove_container(run_result["container_id"])
    file, line = found
    reason = EARLY_OUTPUT_REASON.format(file=file, line=line)
    print("   broken pages:", file, "line", line)
    error = "PHP error: headers already sent by (output started at /app/" + file + ":" + line + ")"
    progress.log(error, "error")

    proposal = None
    could_fix = can_auto_fix(unpacked, manifest)
    if could_fix and ai_fix_allowed:
        step("Looking for a fix")
        progress.log("Looking for a fix to suggest", "warn")
        progress.flush()
        folder = find_build_folder(unpacked, manifest)
        proposal = propose_code_fix(folder, manifest, plan, error, lambda text: redact(text, env))
    result = {"folder": manifest.folder, "success": False, "url": None, "logs": logs, "reason": reason, "proposed_fix": proposal}
    if proposal is None:
        result["next_steps"] = short_steps(["Remove anything before <?php in " + file, "Upload the fixed ZIP"])
    if could_fix and not ai_fix_allowed:
        result["ai_fix_needs_credits"] = True
    return result


# CHANGED (managed databases): also takes project_id, to ask for the project's secrets and database
# connect (frontends): {"variable", "upstream"}, the backend to send /api to
# network_name: the name other apps can reach this one by
# ai_fix_allowed: NEW (credits), False when the account can't pay for an AI fix. Then the AI isn't asked, and
# the result says so ("ai_fix_needs_credits"), so the user can add credits and we build it again with the AI
def deploy_one_app(unpacked: str, manifest: Manifest, tag: str, env: dict[str, str], step, progress: Progress, project_id: int | None = None,
                   connect: dict | None = None, network_name: str | None = None, ai_fix_allowed: bool = True) -> dict:
    # CHANGED (managed databases): app_folder moved up here, because generate() needs it now
    app_folder = os.path.join(unpacked, manifest.folder or "")
    plan = generate(manifest, app_folder)
    if plan["error"] is not None:
        print("   no Dockerfile:", plan["error"])
        return {"folder": manifest.folder, "success": False, "url": None, "logs": "no Dockerfile: " + plan["error"], "reason": UNSUPPORTED_REASON, "next_steps": UNSUPPORTED_STEPS}

    # variables we know this app can't run without: stop now instead of building for nothing
    # CHANGED (managed databases): first fill in what we can make ourselves, so we only ask for the rest
    if plan["plan"].framework == "laravel":
        ensure_secrets(project_id, ["APP_KEY"], env, progress)
    # CHANGED (database summary): says what it found and did, and starts the step's summary line
    database_start = check_database(plan["plan"].framework, app_folder, env, progress, project_id)
    progress.set_database(database_summary(database_start, []))
    # NEW (non-Laravel databases): we only make MySQL, so say what to do for the others
    engine = app_database(plan["plan"].framework, app_folder)
    if engine in OTHER_DATABASES and not has_own_database_settings(env):
        progress.log(OTHER_DATABASES[engine], "warn")
    missing = missing_before_build(plan["plan"].framework, app_folder, env)
    if missing:
        if "DB_HOST" in missing:
            progress.log("Your app needs a database. A local SQLite file isn't deployed, so choose Create a database for me, or add the settings of your own hosted database.", "warn")
        return missing_env_failure(manifest, missing, "missing before build: " + ", ".join(missing))
    for warning in local_address_warnings(env):
        progress.log(warning, "warn")

    # the user's variables. servers read all of them when they start (runtime_env).
    # CHANGED: Vite puts VITE_ names in the browser bundle, and Next.js NEXT_PUBLIC_ names, both at
    # build time. Only those go in at build time, which keeps server secrets out of the image
    browser_env = {}
    for name, value in env.items():
        if name.startswith(BROWSER_PREFIXES):
            browser_env[name] = value
    connect_env = {}
    if connect is not None:
        browser_env[connect["variable"]] = ""      # so the browser asks its own address for /api/...
        connect_env["VIBE_API_UPSTREAM"] = connect["upstream"]
    build_args = {**plan["build_args"], **browser_env}
    runtime_env = {**plan["runtime_env"], **env, **connect_env}
    # NEW (non-Laravel databases): the database we made, also under the names this app may use (DB_USER, MYSQL_HOST...)
    database_env = runtime_names(plan["plan"].framework, app_folder, env)
    runtime_env.update(database_env)

    def edit_dockerfile(text: str) -> str:
        text = add_build_args(text, list(browser_env.keys()))
        if connect is not None:
            text = add_api_proxy(text)
        return text

    dockerfile = edit_dockerfile(plan["dockerfile"])
    run_options = {}
    if network_name is not None:
        run_options["network_name"] = network_name
        if project_id is not None:
            run_options["project_network"] = f"vibe-project-{project_id}"   # NEW (security): this project's own network

    step("Building your app")
    progress.set_stage("build")
    progress.log("Building " + (manifest.folder or "your app"))
    result = build(unpacked, manifest, dockerfile, plan["dockerignore"], tag, build_args, on_line=progress.log)
    port = plan["port"]
    ai_fixed = False      # NEW (credits)
    if not result["ok"]:
        print("   build failed:", last_line(result["logs"]))
        # NEW (download errors): nothing in the app to fix, so don't spend minutes asking the LLM
        if download_failed(result["logs"]):
            progress.log("A download failed. This is on our side, not your code.", "error")
            return {"folder": manifest.folder, "success": False, "url": None, "logs": result["logs"], "reason": DOWNLOAD_REASON, "next_steps": DOWNLOAD_STEPS}
        if not can_auto_fix(unpacked, manifest):
            reason, next_steps = explain(result["logs"])
            return {"folder": manifest.folder, "success": False, "url": None, "logs": result["logs"], "reason": reason, "next_steps": next_steps}
        if not ai_fix_allowed:      # NEW (credits)
            progress.log("The AI could try to fix this, but that needs more credits than you have.", "warn")
            reason, next_steps = explain(result["logs"])
            return {"folder": manifest.folder, "success": False, "url": None, "logs": result["logs"], "reason": reason, "next_steps": next_steps,
                    "ai_fix_needs_credits": True}

        step("Fixing a problem with your app")
        progress.log("The build failed. Trying an automatic fix.", "warn")
        progress.flush()
        try:
            fixed = fix_and_rebuild(
                find_build_folder(unpacked, manifest), plan["plan"], manifest.files, tag, approve_code_fix,
                build_args=build_args,
                edit_dockerfile=edit_dockerfile,
                clean_log=lambda text: redact(text, env),
            )
        except Exception as error:      # the fix loop must never crash the job
            fixed = {"ok": False, "reason": "fix loop crashed: " + str(error)}
        if not fixed["ok"]:
            print("   auto-fix failed:", fixed["reason"])
            logs = result["logs"] + "\n== auto-fix ==\n" + fixed["reason"] + "\n" + fixed.get("log", "")
            reason, next_steps = explain(result["logs"])
            proposal = None
            fix = fixed.get("fix")
            if fix is not None and fix.kind == "code":      # it needs the user's approval
                proposal = to_proposal(find_build_folder(unpacked, manifest), manifest, fix)
            if proposal is not None:
                reason, next_steps = reason or fix.explanation, []      # the page says how to approve it
            return {"folder": manifest.folder, "success": False, "url": None, "logs": logs, "reason": reason, "next_steps": next_steps, "proposed_fix": proposal}
        print("   auto-fix worked after", fixed["attempts"], "attempt(s)")
        progress.log("Automatic fix worked.", "success")
        ai_fixed = True
        port = fixed["plan"].port
        result = {"ok": True, "logs": result["logs"] + "\n== auto-fix worked after " + str(fixed["attempts"]) + " attempt(s) ==\n"}

    step("Starting your app")
    progress.set_stage("start")
    progress.log("Starting " + (manifest.folder or "your app"))
    run_result = run(tag, port, runtime_env, **run_options)
    # CHANGED (generated secrets): if it stopped because of a secret we can make, make it and start again.
    # Each try must add a new secret, so this always ends
    while not run_result["ok"]:
        names = missing_from_crash(run_result["logs"], env, list(read_env_example(app_folder)))
        if not ensure_secrets(project_id, names, env, progress):
            break
        runtime_env.update(env)
        runtime_env.update(database_env)
        run_result = run(tag, port, runtime_env, **run_options)
    if not run_result["ok"]:
        print("   run failed:", first_line(run_result["logs"]))
        for line in run_result["logs"].strip().splitlines()[-25:]:
            progress.log(line)                 # the end of the crash, so the page shows why
        logs = result["logs"] + run_result["logs"]
        missing = missing_from_crash(run_result["logs"], env, list(read_env_example(app_folder)))
        if missing:
            return missing_env_failure(manifest, missing, logs)
        reason, next_steps = explain(run_result["logs"])
        # NEW (script check): it stopped by itself for no reason we know. If it is a script that runs once
        # (not a web app), skip it instead of failing: deploying it could never work
        if reason is None and not run_result.get("timed_out") and can_ask_llm():
            script_reason = looks_like_script(app_folder, manifest.files, manifest.marker_files,
                                              redact(run_result["logs"], env), ask_llm)
            if script_reason is not None:
                print("   skipped, not a web app:", script_reason)
                return {"folder": manifest.folder, "success": False, "skipped": True, "url": None, "logs": logs,
                        "reason": script_reason, "next_steps": ONLY_SCRIPTS_STEPS}
        if reason is None:
            reason, next_steps = CRASHED_REASON, CRASHED_STEPS
            if run_result.get("timed_out"):      # it's still running, it just never answered
                reason, next_steps = NO_ANSWER_REASON.format(port=port), NO_ANSWER_STEPS
        return {"folder": manifest.folder, "success": False, "url": None, "logs": logs, "reason": reason, "next_steps": next_steps}

    # before the database stage, so a broken app never changes the user's database
    broken = check_pages(unpacked, manifest, plan["plan"], run_result, env, step, progress, ai_fix_allowed)
    if broken is not None:
        broken["logs"] = result["logs"] + "\n== app output ==\n" + broken["logs"]
        return broken

    # NEW (managed databases): every app goes through this stage, even when there is nothing to do
    step("Setting up your database")
    progress.set_stage("database")
    container_id = run_result["container_id"]
    database_notes = []
    database_result = set_up_database(plan["plan"].framework, container_id, env, progress, app_folder, database_notes)
    progress.set_database(database_summary(database_start, database_notes))
    if not database_result["ok"]:
        reason, next_steps = MIGRATION_REASON, MIGRATION_STEPS
        logs = result["logs"] + "\n== migrations ==\n" + database_result["logs"]
        if not is_running(container_id):     # the app itself stopped, so the migrations aren't to blame
            reason, next_steps = CRASHED_REASON, CRASHED_STEPS
            crash = container_logs(container_id)
            for line in crash.strip().splitlines()[-25:]:
                progress.log(line)
            logs = logs + "\n" + crash
        remove_container(container_id)
        print("   database setup failed")
        return {"folder": manifest.folder, "success": False, "url": None, "logs": logs, "reason": reason, "next_steps": next_steps}
    if database_result["logs"]:
        result["logs"] = result["logs"] + "\n== migrations ==\n" + database_result["logs"]

    print("   live at", run_result["url"])
    return {"folder": manifest.folder, "success": True, "url": run_result["url"], "logs": result["logs"], "container_id": run_result["container_id"], "port": port,
            "ai_fixed": ai_fixed}


def deploy_job(job: dict, worker_id: str) -> dict:
    path = job["source_path"]
    env = job.get("env", {})

    def step(text: str) -> None:
        set_step(worker_id, job["job_id"], text)

    progress = Progress(job["deployment_id"], env)
    try:
        return deploy_all_apps(job, path, env, step, progress)
    finally:
        progress.flush()     # every line reaches the API before finish is called


def apply_approved(unpacked: str, manifests: list[Manifest], fixes: list[dict], progress: Progress) -> str | None:
    # puts the code changes the user approved into our unpacked copy. Returns an error, or None when all is well
    for fix in fixes:
        matches = [manifest for manifest in manifests if manifest.folder == fix["folder"]]
        if not matches:
            return "no app in " + fix["folder"]
        try:
            apply_approved_fixes(os.path.join(unpacked, fix["folder"]), matches[0], [fix])
        except (ValueError, OSError) as error:
            return str(error)
        for edit in fix["edits"]:
            progress.log("Applied the change you approved to " + fix["folder"] + edit["file"], "success")
    return None


def plan_connection(unpacked: str, manifests: list[Manifest], env: dict[str, str], progress: Progress) -> tuple:
    # (frontend, backend, variable). All None when there is nothing to connect, or it isn't clear how
    pair = find_pair([detect_framework(manifest) for manifest in manifests])
    if pair is None:
        return None, None, None
    frontend, backend = pair
    variable, unset = find_api_variable(os.path.join(unpacked, manifests[frontend].folder), env)
    if variable is None:
        if unset:
            progress.log("Your frontend uses " + ", ".join(unset) + ", but it isn't set. If it's your backend's address, the frontend can't reach it yet.", "warn")
        return None, None, None
    progress.log("Connecting " + manifests[frontend].folder + " to " + manifests[backend].folder + " (" + variable + ")")
    return frontend, backend, variable


# NEW (main address): apps that show pages in the browser. The project's own address should open one of these
PAGE_FRAMEWORKS = {"vite", "next", "static", "angular"}   # CHANGED (Angular)


def shows_pages(manifest: Manifest) -> bool:
    # React Router and Remix count even with server rendering, where the framework is "node-server" like a backend
    # NEW (Angular): with server rendering it's "node-server" too
    return (detect_framework(manifest) in PAGE_FRAMEWORKS or is_react_router(manifest) or is_remix(manifest)
            or is_angular(manifest))


def mentions_address(unpacked: str, manifest: Manifest, env: dict[str, str], subdomain: str) -> bool:
    # does the frontend already use the project's own address (where its backend was), in a variable or its code?
    needle = "//" + subdomain.lower() + "."
    for value in env.values():
        if needle in str(value).lower():
            return True
    for folder, folders, files in os.walk(os.path.join(unpacked, manifest.folder)):
        folders[:] = [name for name in folders if name not in SKIP_FOLDERS]
        for name in files:
            if not (name.endswith(SOURCE_ENDINGS) or name.startswith(".env")):
                continue
            with open(os.path.join(folder, name), errors="replace") as file:
                if needle in file.read().lower():
                    return True
    return False


def pick_main(unpacked: str, manifests: list[Manifest], env: dict[str, str], subdomain: str | None, progress: Progress) -> int:
    # NEW (main address): the app that gets the project's own address. With exactly one frontend, that's the
    # frontend, so the live link opens the app and not the backend's API. Otherwise the first app, as before
    frontends = []
    for position in range(len(manifests)):
        if shows_pages(manifests[position]):
            frontends.append(position)
    if len(manifests) < 2 or len(frontends) != 1 or frontends[0] == 0:
        return 0
    frontend = frontends[0]
    # its code calls the project's own address, so the backend has to stay there or the frontend breaks
    if subdomain and mentions_address(unpacked, manifests[frontend], env, subdomain):
        progress.log("Kept your backend on your project's address, because " + manifests[frontend].folder + " uses that address to reach it", "warn")
        return 0
    return frontend


def give_public_address(service: dict, subdomain: str | None, position: int, main: int, progress: Progress) -> dict:
    # on the server: swaps the app's local address for https://<subdomain>.<our domain>.
    # Returns the service, or a failed result when Caddy didn't take the new address
    if not subdomain:
        return service
    name = subdomain if position == main else subdomain + "--" + str(position + 1)
    result = publish(name, service["url"])
    if result["url"] is not None:
        service["url"] = result["url"]
    elif result["error"] is not None:
        # CHANGED: this used to be a warning on a live deployment. But the address still points at the
        # previous version, and going live makes the API stop that version, so the site would go down.
        # Failing keeps the previous version live and serving. This app isn't reachable, so it is removed
        print("   publish failed:", result["error"])
        remove_container(service["container_id"])
        return {"folder": service["folder"], "success": False, "url": None,
                "logs": service["logs"] + "\n== public address ==\n" + result["error"],
                "reason": ADDRESS_REASON, "next_steps": ADDRESS_STEPS}
    return service


def deploy_all_apps(job: dict, path: str, env: dict[str, str], step, progress: Progress) -> dict:
    progress.set_stage("source")
    progress.log("Reading your ZIP")
    try:
        manifests = inspect(path)
    except ValueError as error:
        print("   inspect failed:", error)
        reason, next_steps = NO_APP_REASON, NO_APP_STEPS
        if "too many files" in str(error):
            reason, next_steps = TOO_MANY_FILES_REASON, TOO_MANY_FILES_STEPS
        elif "too big" in str(error):
            reason, next_steps = TOO_BIG_REASON, TOO_BIG_STEPS
        progress.log(reason, "error")
        return {"success": False, "url": None, "logs": "inspect failed: " + str(error), "reason": reason, "next_steps": next_steps, "services": []}
    if not manifests:
        progress.log(NO_APP_REASON, "error")
        return {"success": False, "url": None, "logs": "inspect found no apps", "reason": NO_APP_REASON, "next_steps": NO_APP_STEPS, "services": []}
    for manifest in manifests:
        progress.log("Found " + (manifest.folder or "an app") + " (" + str(manifest.app_type) + ")")
    # NEW (serverless functions): folders that can't run as a website here are left out before anything is built,
    # so they never fail the deployment. If nothing else is left, say so plainly
    left_out = [manifest for manifest in manifests if manifest.skip_reason]
    manifests = [manifest for manifest in manifests if not manifest.skip_reason]
    for manifest in left_out:
        print("   left out:", manifest.folder, manifest.skip_reason)
        progress.log("Skipped " + manifest.folder + ": " + manifest.skip_reason, "warn")
    if not manifests:
        reason = left_out[0].skip_reason + " We host websites and APIs that keep running."
        return {"success": False, "url": None, "logs": "only serverless functions: " + ", ".join(manifest.folder for manifest in left_out),
                "reason": reason, "next_steps": ONLY_SCRIPTS_STEPS, "services": []}

    results = {}         # position in the ZIP -> result. A backend can be deployed before its frontend
    unpacked = unpack_upload(path)
    try:
        fix_error = apply_approved(unpacked, manifests, job.get("approved_fixes") or [], progress)
        if fix_error is not None:
            progress.log(FIX_FAILED_REASON, "error")
            return {"success": False, "url": None, "logs": "approved fix failed: " + fix_error, "reason": FIX_FAILED_REASON, "next_steps": FIX_FAILED_STEPS, "services": []}

        order = list(range(len(manifests)))
        # the app that gets the project's own address. The others get <subdomain>--<number>
        main = pick_main(unpacked, manifests, env, job.get("subdomain"), progress)     # CHANGED: was always 0
        frontend, backend, variable = plan_connection(unpacked, manifests, env, progress)
        if variable is not None:
            order = [backend, frontend]
            main = frontend
            # a new name every time, so a retry never reaches an older copy of the backend
            backend_name = "deployment-" + str(job["deployment_id"]) + "-api-" + secrets.token_hex(4)

        for position in order:
            manifest = manifests[position]
            number = position + 1
            print("   app", number, "of", len(manifests), ":", manifest.folder, manifest.app_type)
            tag = "deployment-" + str(job["deployment_id"]) + "-" + str(number)
            options = {}
            if variable is not None and position == backend:
                options = {"network_name": backend_name}
            if variable is not None and position == frontend:
                if not results[backend]["success"]:
                    progress.log("Skipped " + manifest.folder + " because its backend didn't start", "warn")
                    continue
                options = {
                    "network_name": tag + "-" + secrets.token_hex(4),
                    "connect": {"variable": variable, "upstream": backend_name + ":" + str(results[backend]["port"])},
                }
            service = deploy_one_app(unpacked, manifest, tag, env, step, progress, job.get("project_id"),
                                     ai_fix_allowed=job.get("ai_fix_allowed", True), **options)
            if service.get("skipped"):      # NEW (script check): not a web app, so it doesn't count as a failure
                progress.log("Skipped " + (manifest.folder or "this folder") + ": " + service["reason"], "warn")
                results[position] = service
                continue
            if service["success"]:
                service = give_public_address(service, job.get("subdomain"), position, main, progress)   # CHANGED: can fail now
            if service["success"]:
                progress.log((manifest.folder or "Your app") + " is running at " + service["url"], "success")
            else:
                progress.log(service.get("reason") or "This app could not be deployed.", "error")
            results[position] = service
    finally:
        shutil.rmtree(unpacked)
    services = [results[position] for position in sorted(results)]      # back in the ZIP's order
    # NEW (script check): skipped scripts are left out. If nothing else was there, say so plainly
    skipped = [service for service in services if service.get("skipped")]
    services = [service for service in services if not service.get("skipped")]
    if skipped and not services:
        reason = skipped[0]["reason"] + " We host websites and APIs that keep running."
        progress.log(reason, "error")
        logs = "".join("== " + service["folder"] + " ==\n" + service["logs"] + "\n" for service in skipped)
        return {"success": False, "url": None, "logs": logs, "reason": reason, "next_steps": ONLY_SCRIPTS_STEPS, "services": []}

    success = True
    url = None
    logs = ""
    reason = None
    missing_env = []
    next_steps = []
    proposed_fix = None
    needs_credits = False      # NEW (credits): an app that failed could get an AI fix, but the account can't pay for it
    main_url = results.get(main, {}).get("url") if results.get(main, {}).get("success") else None
    for service in services:
        if not service["success"]:
            success = False
            needs_credits = needs_credits or service.get("ai_fix_needs_credits", False)
            if reason is None:
                reason = service.get("reason")   # the first app that failed explains it
                missing_env = service.get("missing_env", [])
                next_steps = service.get("next_steps", [])
                proposed_fix = service.get("proposed_fix")
        if url is None:
            url = main_url or service["url"]
        logs = logs + "== " + service["folder"] + " ==\n" + service["logs"] + "\n"
    if success:
        step("Live")
    return {"success": success, "url": url, "logs": logs, "reason": reason, "services": services, "missing_env": missing_env, "next_steps": next_steps, "proposed_fix": proposed_fix,
            "ai_fixed": success and any(service.get("ai_fixed") for service in services), "ai_fix_needs_credits": needs_credits}


def main() -> None:
    worker_id = sys.argv[1]
    print(worker_id, "started")
    while True:
        job = claim(worker_id)
        if job is None:
            time.sleep(POLL_SECONDS)
            continue
        print(worker_id, "got job", job["job_id"], "for", job["source_path"])
        stop_heartbeat = keep_alive(worker_id, job["job_id"])
        try:
            outcome = deploy_job(job, worker_id)
        except Exception as error:
            outcome = {"success": False, "url": None, "logs": "worker error: " + str(error), "reason": None, "services": []}

        stop_heartbeat.set()
        finish(worker_id, job["job_id"], outcome)


if __name__ == "__main__":
    main()