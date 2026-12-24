# Tests the code changes users approve, and connecting a frontend to its backend.
# Needs no API, no Docker and no AI: those parts are replaced with stand-ins.
import os
import sys
import tempfile
import zipfile
os.environ["API_URL"] = "http://127.0.0.1:1"      # nothing listens here, so a real request can't get through
os.environ["WORKER_TOKEN"] = "test"
os.environ["GEMINI_API_KEY"] = "test"
os.environ["AUTO_FIX"] = "on"
os.environ["AUTO_FIX_CODE"] = "on"                # an old setting: it must not skip the approval
import worker
import vibe_agent.fixer.propose as propose
from vibe_agent.connect import add_api_proxy, find_api_variable, find_pair
from vibe_agent.fixer.fix_suggestion import FixSuggestion
from vibe_agent.manifest import Manifest

results = []
def check(name, got, want):
    ok = got == want; results.append(ok); print(("PASS " if ok else "FAIL ") + name, "->", got)

def make_folder(files):
    folder = tempfile.mkdtemp()
    for name, text in files.items():
        path = os.path.join(folder, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as file: file.write(text.encode())
    return folder

def read(folder, name):
    with open(os.path.join(folder, name), "rb") as file: return file.read().decode()

def manifest_for(files, folder="", **extra):
    return Manifest(folder=folder, markers=[], marker_files=extra.pop("marker_files", {}), files=list(files), **extra)

def fix(find="\n<?php", replace="<?php", file="routes/api.php", folder=""):
    return {"folder": folder, "explanation": "why", "edits": [{"file": file, "find": find, "replace": replace}]}

def try_apply(files, saved, listed=None):
    folder = make_folder(files)
    try:
        propose.apply_approved_fixes(folder, manifest_for(listed or files), [saved])
        return "applied", folder
    except (ValueError, OSError):
        return "refused", folder

print("--- finding the Laravel error")
LOG = "ERROR: Cannot modify header information - headers already sent by (output started at /app/routes/api.php:1) at /app/vendor/x.php:328"
check("finds the file and line", propose.find_early_output(LOG), ("routes/api.php", "1"))
check("other logs are fine", propose.find_early_output("FrankenPHP started"), None)

print("--- applying an approved change")
answer, folder = try_apply({"routes/api.php": "\n<?php echo 1;"}, fix())
check("the empty line goes", (answer, read(folder, "routes/api.php")), ("applied", "<?php echo 1;"))
answer, folder = try_apply({"a.php": "one\r\ntwo\r\n"}, fix("two", "2", "a.php"))
check("Windows line endings stay", (answer, read(folder, "a.php")), ("applied", "one\r\n2\r\n"))
answer, folder = try_apply({"a.php": "x x"}, fix("x", "y", "a.php"))
check("text found twice: refused, and nothing changes", (answer, read(folder, "a.php")), ("refused", "x x"))
check("text not found: refused", try_apply({"a.php": "x"}, fix("z", "y", "a.php"))[0], "refused")
check("a change that changes nothing: refused", try_apply({"a.php": "x"}, fix("x", "x", "a.php"))[0], "refused")
check("a file that isn't in the project: refused", try_apply({"a.php": "x"}, fix("x", "y", "../a.php"))[0], "refused")
check(".env: refused", try_apply({".env": "x"}, fix("x", "y", ".env"))[0], "refused")
check("composer.lock: refused", try_apply({"composer.lock": "x"}, fix("x", "y", "composer.lock"))[0], "refused")
two = {"folder": "", "explanation": "", "edits": fix("x", "y", "a.php")["edits"] + fix("no", "y", "b.php")["edits"]}
answer, folder = try_apply({"a.php": "x", "b.php": "x"}, two)
check("if one edit can't be made, none are", (answer, read(folder, "a.php")), ("refused", "x"))
folder = make_folder({"package.json": "old"})
manifest = manifest_for(["package.json"], marker_files={"package.json": "old"})
propose.apply_approved_fixes(folder, manifest, [fix("old", "new", "package.json")])
check("the build plan sees an edited package.json", manifest.marker_files["package.json"], "new")

print("--- asking the LLM")
files = {"routes/api.php": "\n<?php // super-secret", "routes/web.php": "<?php"}
folder = make_folder(files); manifest = manifest_for(files)
class Plan:
    framework = "laravel"
    def model_dump_json(self, indent=2): return "{}"
prompts = []
def llm(*answers):
    answers = list(answers); prompts.clear()
    def suggest(prompt):
        prompts.append(prompt); answer = answers.pop(0)
        if isinstance(answer, Exception): raise answer
        return FixSuggestion(**answer)
    propose.suggest_fix = suggest
def ask(): return propose.propose_code_fix(folder, manifest, Plan(), "at /app/routes/api.php:1", lambda t: t.replace("super-secret", "[hidden]"))
good = {"kind": "code", "explanation": "why", "edits": fix()["edits"]}
llm(good)
check("a good answer becomes a suggestion", ask(), fix())
check("only the file in the error is sent", ("routes/api.php ---" in prompts[0], "routes/web.php ---" in prompts[0]), (True, False))
check("without the user's values", "super-secret" in prompts[0], False)
check("and the code isn't changed", read(folder, "routes/api.php"), files["routes/api.php"])
bad = {**good, "edits": fix("not there")["edits"]}
llm(bad, good); check("a bad answer, then a good one", ask(), fix())
llm(bad, RuntimeError("no network")); check("no good answer -> no suggestion", ask(), None)
llm({**good, "edits": []}, {**good, "edits": []}); check("no edits -> no suggestion", ask(), None)
check("approval can't be turned off", worker.approve_code_fix(None), False)

print("--- when to connect a frontend and a backend")
check("Vite + Laravel, either order", (find_pair(["vite", "laravel"]), find_pair(["fastapi", "vite"])), ((0, 1), (1, 0)))
check("not clear: two frontends, two backends, three apps, one app", [find_pair(f) for f in (["vite", "vite"], ["laravel", "flask"], ["vite", "laravel", "flask"], ["vite"])], [None] * 4)
check("not clear: Next.js or an unknown app", [find_pair(["vite", "next"]), find_pair(["vite", "UNKNOWN"])], [None, None])
def variable(code, env={}): return find_api_variable(make_folder({"src/a.jsx": code}), env)
V = "import.meta.env.VITE_API_URL"
check('VITE_API_URL + "/api/..."', variable(f'fetch({V} + "/api/login"); fetch({V} +\n `/api/x/${{id}}`)')[0], "VITE_API_URL")
check("`${VITE_API_URL}/api/...`", variable("fetch(`${" + V + "}/api/login`)")[0], "VITE_API_URL")
check("the user set it -> leave it alone", variable(f'fetch({V} + "/api/login")', {"VITE_API_URL": "https://x"}), (None, []))
check("also used without /api/ -> not clear, but mentioned", variable(f'fetch({V} + "/api/a"); fetch({V} + "/sanctum")'), (None, ["VITE_API_URL"]))
check("two variables -> not clear", variable(f'fetch({V} + "/api/a"); fetch(import.meta.env.VITE_B_URL + "/api/b")')[0], None)
check("none", variable("fetch('/api/a')"), (None, []))
check("the proxy is only added to our Caddy image", ("reverse_proxy" in add_api_proxy("FROM caddy:2-alpine\n"), add_api_proxy("FROM node\n")), (True, "FROM node\n"))

print("--- whole jobs (Docker, the API and the AI replaced)")
class Log:
    def __init__(self): self.lines = []
    def set_stage(self, stage): pass
    def log(self, text, level=None): self.lines.append(text)
    def set_database(self, summary): pass
    def flush(self): pass

ZIP = {
    "shop/frontend/package.json": '{"devDependencies": {"vite": "1"}, "scripts": {"build": "vite build"}}',
    "shop/frontend/index.html": "<html>", "shop/frontend/vite.config.js": "",
    "shop/frontend/src/a.jsx": f'fetch({V} + "/api/login")',
    "shop/backend/composer.json": '{"require": {"laravel/framework": "^12.0"}}',
    "shop/backend/artisan": "", "shop/backend/routes/api.php": "\n<?php",
}
def job(app_log="", approved=(), llm_fix=None, backend_starts=True, env=None, build_fix=None, subdomain=None, publish_fails=()):
    path = os.path.join(tempfile.mkdtemp(), "a.zip")
    with zipfile.ZipFile(path, "w") as z:
        for name, text in ZIP.items(): z.writestr(name, text)
    seen = {"built": [], "runs": [], "removed": [], "migrated": 0, "code": None, "manifests": worker.inspect(path)}
    def build(unpacked, manifest, dockerfile, ignore, tag, args, on_line=None):
        seen["built"].append((manifest.folder, dockerfile, dict(args)))
        seen["code"] = read(unpacked, "shop/backend/routes/api.php")
        return {"ok": build_fix is None, "logs": "built"}
    def run(tag, port, runtime_env, **options):
        seen["runs"].append((tag, port, dict(runtime_env), options))
        if port == 8080 and not backend_starts: return {"ok": False, "logs": "crash"}
        return {"ok": True, "url": "http://" + tag, "container_id": tag}
    def migrate(container_id, on_line):
        seen["migrated"] += 1; return {"ok": True, "logs": ""}
    worker.build, worker.run, worker.run_laravel_migrations = build, run, migrate
    worker.finish_one_request = lambda url: None
    worker.container_logs = lambda container_id: app_log
    worker.remove_container = seen["removed"].append
    worker.is_running = lambda container_id: True
    worker.post = lambda path, body: (204, None)
    worker.ask_api = lambda path, body: None
    def publish(name, url):   # Caddy: names in publish_fails don't get their address
        seen.setdefault("published", []).append(name)
        if name in publish_fails: return {"url": None, "error": "caddy reload failed"}
        return {"url": "https://" + name + ".example.test", "error": None}
    worker.publish = publish
    worker.fix_and_rebuild = lambda *a, **k: {"ok": False, "reason": "Code fix needs your approval", "fix": build_fix, "log": ""}
    llm(*[llm_fix or RuntimeError("no answer")] * 2)
    log = Log()
    all_env = {"APP_KEY": "x" * 10, "DATABASE_URL": "mysql://db", "DB_URL": "mysql://db", **(env or {})}
    data = {"deployment_id": 7, "approved_fixes": list(approved), "subdomain": subdomain}
    return worker.deploy_all_apps(data, path, all_env, lambda t: None, log), seen, log

outcome, seen, log = job()
front = [b for b in seen["built"] if "frontend" in b[0]][0]
check("both apps deploy, backend first", (outcome["success"], [b[0] for b in seen["built"]]), (True, ["shop/backend/", "shop/frontend/"]))
alias = seen["runs"][0][3]["network_name"]
check("the frontend gets the backend's name and port", seen["runs"][1][2]["VIBE_API_UPSTREAM"], alias + ":8080")
check("it is built with an empty VITE_API_URL", (front[2]["VITE_API_URL"], "ARG VITE_API_URL" in front[1], "reverse_proxy" in front[1]), ("", True, True))
in_zip_order = [m.folder for m in seen["manifests"]]
check("results stay in the ZIP's order, so the project's URL is the same app as before",
      ([s["folder"] for s in outcome["services"]], outcome["url"]), (in_zip_order, outcome["services"][0]["url"]))
check("a retry uses a new name", job()[1]["runs"][0][3]["network_name"] != alias, True)
outcome, seen, log = job(env={"VITE_API_URL": "https://mine"})
check("the user's VITE_API_URL is kept, nothing is connected", ([r[3] for r in seen["runs"]], [b[2].get("VITE_API_URL") for b in seen["built"] if "frontend" in b[0]]), ([{}, {}], ["https://mine"]))
outcome, seen, log = job(backend_starts=False)
check("the backend fails -> the frontend is skipped", (outcome["success"], len(seen["built"]), outcome["reason"]), (False, 1, worker.CRASHED_REASON))

llm_answer = {"kind": "runtime", "explanation": "why", "edits": fix()["edits"]}
expected = fix(folder="shop/backend/")
outcome, seen, log = job(app_log=LOG, llm_fix=llm_answer)
check("broken pages -> not live, and the change is suggested", (outcome["success"], outcome["proposed_fix"]), (False, expected))
check("nothing was changed or migrated, and the container is gone", (seen["code"], seen["migrated"], len(seen["removed"])), ("\n<?php", 0, 1))
outcome, seen, log = job(app_log=LOG)
check("no good suggestion -> clear reason and steps", (outcome["proposed_fix"], "routes/api.php (line 1)" in outcome["reason"], len(outcome["next_steps"])), (None, True, 2))
outcome, seen, log = job(approved=[expected])
check("approved -> built with the change, and live", (outcome["success"], seen["code"]), (True, "<?php"))
check("the page says so", "Applied the change you approved to shop/backend/routes/api.php" in log.lines, True)

print("--- the public address (Caddy replaced)")
outcome, seen, log = job(subdomain="shop")
check("both get an address: the frontend the project's, the backend --N", (outcome["success"], outcome["url"], sorted(seen["published"])),
      (True, "https://shop.example.test", ["shop", "shop--" + str(in_zip_order.index("shop/backend/") + 1)]))
outcome, seen, log = job(subdomain="shop", publish_fails=("shop",))
check("the frontend's address fails -> not live, so the previous version stays up", (outcome["success"], outcome["reason"], outcome["next_steps"]),
      (False, worker.ADDRESS_REASON, worker.ADDRESS_STEPS))
front_result = [r for r in outcome["services"] if "frontend" in r["folder"]][0]
check("its container is removed and it has no container id", (len(seen["removed"]), front_result.get("container_id"), front_result["success"]), (1, None, False))
check("the page says why", worker.ADDRESS_REASON in log.lines, True)
check("and why is in the logs", "caddy reload failed" in front_result["logs"], True)
backend_name = "shop--" + str(in_zip_order.index("shop/backend/") + 1)
outcome, seen, log = job(subdomain="shop", publish_fails=(backend_name,))
check("the backend's address fails -> not live, and the frontend is skipped", (outcome["success"], outcome["reason"], len(seen["built"])), (False, worker.ADDRESS_REASON, 1))
outcome, seen, log = job()
check("no subdomain (local) -> no address asked for, still live", (outcome["success"], seen.get("published")), (True, None))
for name, wrong in [("doesn't fit", fix("nope", "x", folder="shop/backend/")), ("is for another app", fix(folder="other/"))]:
    outcome, seen, log = job(approved=[wrong])
    check("an approved change that " + name + " -> stops before building", (outcome["reason"], seen["built"]), (worker.FIX_FAILED_REASON, []))
outcome, seen, log = job(build_fix=FixSuggestion(**good))
check("a build failure can suggest a change too", (outcome["success"], outcome["proposed_fix"]), (False, expected))
sent = []
worker.post = lambda path, body: (sent.append(body), (200, None))[1]
worker.finish("w", 1, outcome)
check("the suggestion is sent to the API", sent[0]["proposed_fix"], expected)

print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
