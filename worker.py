import json
import os
import re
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
from vibe_agent.generator.planner import make_build_plan
from vibe_agent.generator.render import render_dockerfile, render_dockerignore
from vibe_agent.fixer.loop import fix_and_rebuild
from vibe_agent.builder.builder import find_build_folder
from vibe_agent.missing_env import missing_before_build, missing_from_crash, read_env_example, local_address_warnings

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
        # stage keys are shared with the frontend: queued, source, build, start, ready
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
TOO_MANY_FILES_REASON = "Your ZIP has more than 2000 files. Zip only your project's own files and try again."
MISSING_ENV_REASON = "Your app needs settings it doesn't have yet: {names}. Add them and deploy again."
TOO_BIG_REASON = "Your ZIP is over 200 MB when unzipped. Remove large files like videos or datasets and try again."

# auto-fix: when a build fails, Kene's fix loop asks the LLM what went wrong and rebuilds (up to 3 times).
# AUTO_FIX=off turns it off. It also needs GEMINI_API_KEY in .env.
# AUTO_FIX_CODE=on also lets it edit the user's code (only the unpacked copy, never their ZIP).
# Off by default: plan fixes (commands, port, versions) only.
AUTO_FIX = os.getenv("AUTO_FIX", "on") == "on"
AUTO_FIX_CODE = os.getenv("AUTO_FIX_CODE", "off") == "on"


def redact(text: str, env: dict[str, str]) -> str:
    # same rule as the API: hide every user value (4+ characters) before it leaves the worker
    for value in env.values():
        if len(value) >= 4:
            text = text.replace(value, "●●●● redacted")
    return text


def can_auto_fix(unpacked: str, manifest: Manifest) -> bool:
    if not AUTO_FIX or not os.getenv("GEMINI_API_KEY"):
        return False
    # the fix loop reads files relative to the folder it builds in,
    # so only use it when the app builds in its own folder (not from a workspace root)
    app_folder = os.path.normpath(os.path.join(unpacked, manifest.folder))
    return os.path.normpath(find_build_folder(unpacked, manifest)) == app_folder


def approve_code_fix(fix) -> bool:
    if AUTO_FIX_CODE:
        print("   applying code fix:", fix.explanation)
    return AUTO_FIX_CODE


def plain_reason(logs: str) -> str | None:
    if 'Missing script: "build"' in logs:
        return "We couldn't find how to build your app. Your package.json needs a \"build\" script."
    match = re.search(r'(?:Could not resolve|failed to resolve import) "([^"]+)"', logs) or re.search(r"Cannot find module '([^']+)'", logs)
    if match:
        return "A file your code imports is missing: " + match.group(1) + ". Check the file name matches exactly, including capital letters."
    match = re.search(r"ModuleNotFoundError: No module named '([^']+)'", logs)
    if match:
        return "Your app uses the Python package " + match.group(1) + ", but it isn't in requirements.txt."
    if "ERESOLVE" in logs:
        return "Your app's packages don't work together. Run npm install on your computer, then upload again."
    if logs.startswith("Build took longer than"):
        return "Your app took too long to build. Try removing unused packages and upload again."
    return None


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


def generate(manifest: Manifest) -> dict:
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
    return {"folder": manifest.folder, "success": False, "url": None, "logs": logs, "reason": reason, "missing_env": names}


def deploy_one_app(unpacked: str, manifest: Manifest, tag: str, env: dict[str, str], step, progress: Progress) -> dict:
    plan = generate(manifest)
    if plan["error"] is not None:
        print("   no Dockerfile:", plan["error"])
        return {"folder": manifest.folder, "success": False, "url": None, "logs": "no Dockerfile: " + plan["error"], "reason": UNSUPPORTED_REASON}

    # variables we know this app can't run without: stop now instead of building for nothing
    app_folder = os.path.join(unpacked, manifest.folder or "")
    missing = missing_before_build(plan["plan"].framework, app_folder, env)
    if missing:
        if "DB_HOST" in missing:
            progress.log("Your app needs a database. A local SQLite file isn't deployed, so connect a hosted MySQL or PostgreSQL database (for example from Aiven or Neon) and add its settings.", "warn")
        return missing_env_failure(manifest, missing, "missing before build: " + ", ".join(missing))
    for warning in local_address_warnings(env):
        progress.log(warning, "warn")

    # the user's variables. servers read all of them when they start (runtime_env).
    # Vite only puts VITE_ names in the browser bundle, so only those go in at build time,
    # which keeps server secrets out of the image
    browser_env = {}
    for name, value in env.items():
        if name.startswith("VITE_"):
            browser_env[name] = value
    build_args = {**plan["build_args"], **browser_env}
    runtime_env = {**plan["runtime_env"], **env}
    dockerfile = add_build_args(plan["dockerfile"], list(browser_env.keys()))

    step("Building your app")
    progress.set_stage("build")
    progress.log("Building " + (manifest.folder or "your app"))
    result = build(unpacked, manifest, dockerfile, plan["dockerignore"], tag, build_args, on_line=progress.log)
    port = plan["port"]
    if not result["ok"]:
        print("   build failed:", last_line(result["logs"]))
        if not can_auto_fix(unpacked, manifest):
            return {"folder": manifest.folder, "success": False, "url": None, "logs": result["logs"], "reason": plain_reason(result["logs"])}

        step("Fixing a problem with your app")
        progress.log("The build failed. Trying an automatic fix.", "warn")
        progress.flush()
        try:
            fixed = fix_and_rebuild(
                find_build_folder(unpacked, manifest), plan["plan"], manifest.files, tag, approve_code_fix,
                build_args=build_args,
                edit_dockerfile=lambda text: add_build_args(text, list(browser_env.keys())),
                clean_log=lambda text: redact(text, env),
            )
        except Exception as error:      # the fix loop must never crash the job
            fixed = {"ok": False, "reason": "fix loop crashed: " + str(error)}
        if not fixed["ok"]:
            print("   auto-fix failed:", fixed["reason"])
            logs = result["logs"] + "\n== auto-fix ==\n" + fixed["reason"] + "\n" + fixed.get("log", "")
            return {"folder": manifest.folder, "success": False, "url": None, "logs": logs, "reason": plain_reason(result["logs"])}
        print("   auto-fix worked after", fixed["attempts"], "attempt(s)")
        progress.log("Automatic fix worked.", "success")
        port = fixed["plan"].port
        result = {"ok": True, "logs": result["logs"] + "\n== auto-fix worked after " + str(fixed["attempts"]) + " attempt(s) ==\n"}

    step("Starting your app")
    progress.set_stage("start")
    progress.log("Starting " + (manifest.folder or "your app"))
    run_result = run(tag, port, runtime_env)
    if not run_result["ok"]:
        print("   run failed:", first_line(run_result["logs"]))
        for line in run_result["logs"].strip().splitlines()[-25:]:
            progress.log(line)                 # the end of the crash, so the page shows why
        logs = result["logs"] + run_result["logs"]
        missing = missing_from_crash(run_result["logs"], env, list(read_env_example(app_folder)))
        if missing:
            return missing_env_failure(manifest, missing, logs)
        reason = plain_reason(run_result["logs"]) or CRASHED_REASON
        return {"folder": manifest.folder, "success": False, "url": None, "logs": logs, "reason": reason}

    print("   live at", run_result["url"])
    return {"folder": manifest.folder, "success": True, "url": run_result["url"], "logs": result["logs"], "container_id": run_result["container_id"]}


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


def deploy_all_apps(job: dict, path: str, env: dict[str, str], step, progress: Progress) -> dict:
    progress.set_stage("source")
    progress.log("Reading your ZIP")
    try:
        manifests = inspect(path)
    except ValueError as error:
        print("   inspect failed:", error)
        reason = NO_APP_REASON
        if "too many files" in str(error):
            reason = TOO_MANY_FILES_REASON
        elif "too big" in str(error):
            reason = TOO_BIG_REASON
        progress.log(reason, "error")
        return {"success": False, "url": None, "logs": "inspect failed: " + str(error), "reason": reason, "services": []}
    if not manifests:
        progress.log(NO_APP_REASON, "error")
        return {"success": False, "url": None, "logs": "inspect found no apps", "reason": NO_APP_REASON, "services": []}
    for manifest in manifests:
        progress.log("Found " + (manifest.folder or "an app") + " (" + str(manifest.app_type) + ")")

    services = []
    unpacked = unpack_upload(path)
    try:
        for number, manifest in enumerate(manifests, start=1):
            print("   app", number, "of", len(manifests), ":", manifest.folder, manifest.app_type)
            tag = "deployment-" + str(job["deployment_id"]) + "-" + str(number)
            service = deploy_one_app(unpacked, manifest, tag, env, step, progress)
            if service["success"]:
                progress.log((manifest.folder or "Your app") + " is running at " + service["url"], "success")
            else:
                progress.log(service.get("reason") or "This app could not be deployed.", "error")
            services.append(service)
    finally:
        shutil.rmtree(unpacked)

    success = True
    url = None
    logs = ""
    reason = None
    missing_env = []
    for service in services:
        if not service["success"]:
            success = False
            if reason is None:
                reason = service.get("reason")   # the first app that failed explains it
                missing_env = service.get("missing_env", [])
        if url is None:
            url = service["url"]
        logs = logs + "== " + service["folder"] + " ==\n" + service["logs"] + "\n"
    if success:
        step("Live")
    return {"success": success, "url": url, "logs": logs, "reason": reason, "services": services, "missing_env": missing_env}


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