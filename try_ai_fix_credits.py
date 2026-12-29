# NEW (credits): tests that the AI is only asked for a fix when the account can pay for one, and that the
# backend is told what happened. No Docker, no network
import os, sys, tempfile, zipfile
os.environ["API_URL"] = "http://127.0.0.1:1"; os.environ["WORKER_TOKEN"] = "test"
from types import SimpleNamespace
import worker

results = []
def check(name, got, want):
    ok = got == want; results.append(ok); print(("PASS " if ok else "FAIL ") + name, "->", got)

zip_path = os.path.join(tempfile.mkdtemp(), "a.zip")
with zipfile.ZipFile(zip_path, "w") as z:
    z.writestr("index.html", "<h1>hi</h1>")
asked, sent, lines = [], [], []
fix_works = True
def fix(*a, **k):
    asked.append(1)
    return {"ok": True, "attempts": 1, "plan": SimpleNamespace(port=80)} if fix_works else {"ok": False, "reason": "test"}
worker.fix_and_rebuild = fix
worker.can_auto_fix = lambda *a: True
worker.run = lambda *a, **k: {"ok": True, "url": "http://localhost:1", "container_id": "c1", "logs": ""}
worker.set_step = lambda *a: None
worker.post = lambda path, body: (sent.append(body), (200, {}))[1]
worker.set_up_database = lambda *a, **k: {"ok": True, "logs": ""}
worker.Progress = lambda *a: SimpleNamespace(log=lambda text, level=None: lines.append(text), set_stage=lambda s: None, flush=lambda: None, set_database=lambda *a: None)

def deploy(build_ok, **job):
    asked.clear(); lines.clear()
    worker.build = lambda *a, **k: {"ok": build_ok, "logs": "" if build_ok else "ERROR: 5.0 SyntaxError: Unexpected token"}
    outcome = worker.deploy_job({"job_id": 1, "deployment_id": 1, "source_path": zip_path, **job}, "w")
    worker.finish("w", 1, outcome)
    body = sent[-1]
    return body["success"], len(asked), body["ai_fixed"], body["ai_fix_needs_credits"]

# (it worked, times the AI was asked, ai_fixed, ai_fix_needs_credits)
check("nothing wrong", deploy(True, ai_fix_allowed=True), (True, 0, False, False))
check("nothing wrong, no credits", deploy(True, ai_fix_allowed=False), (True, 0, False, False))
check("the AI fixed it", deploy(False, ai_fix_allowed=True), (True, 1, True, False))
check("no credits: the AI isn't asked", deploy(False, ai_fix_allowed=False), (False, 0, False, True))
check("the log says why", "The AI could try to fix this, but that needs more credits than you have." in lines, True)
check("an older backend says nothing about credits: as before", deploy(False), (True, 1, True, False))
fix_works = False
check("the AI couldn't fix it", deploy(False, ai_fix_allowed=True), (False, 1, False, False))
worker.can_auto_fix = lambda *a: False
check("auto-fix is off: credits wouldn't help", deploy(False, ai_fix_allowed=False), (False, 0, False, False))

print("--- a page that is broken while the app runs (Laravel)")
worker.can_auto_fix = lambda *a: True
worker.finish_one_request = lambda url: None
worker.container_logs = lambda container: ""
worker.find_early_output = lambda logs: ("a.php", "1")
worker.remove_container = lambda container: None
proposed = []
worker.propose_code_fix = lambda *a: (proposed.append(1), None)[1]
worker.find_build_folder = lambda *a: "/tmp"
def pages(allowed):
    proposed.clear()
    r = worker.check_pages("/tmp", SimpleNamespace(folder=""), SimpleNamespace(framework="laravel"), {"url": "", "container_id": "c"}, {},
                           lambda text: None, worker.Progress(), allowed)
    return len(proposed), r.get("ai_fix_needs_credits", False)
check("enough credits", pages(True), (1, False))
check("no credits", pages(False), (0, True))

print(); print(sum(results), "of", len(results), "passed")
sys.exit(0 if all(results) else 1)
