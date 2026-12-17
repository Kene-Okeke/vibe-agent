# NEW (download errors): tests that a failed download is told apart from a problem in the user's app,
# and that it ends the deployment straight away, without asking the LLM. No Docker, no network
import os, sys
os.environ["API_URL"] = "http://127.0.0.1:1"; os.environ["WORKER_TOKEN"] = "test"
import worker

results = []
def check(name, got, want):
    ok = got == want; results.append(ok); print(("PASS " if ok else "FAIL ") + name, "->", got)

def failed_step(*lines):
    return "#9 DONE 1.0s\n------\n > [stage-2 3/7] RUN something:\n" + "\n".join(lines) + "\n------\nERROR: failed to build: failed to solve: process did not complete successfully: exit code: 1"

APT = "131.0 E: Failed to fetch http://deb.debian.org/debian/pool/x.deb  File has unexpected size (31880 != 275220). Mirror sync in progress?"
check("apt", worker.download_failed(failed_step(APT)), True)
check("npm", worker.download_failed(failed_step("12.1 npm error code ECONNRESET", "12.1 npm error network aborted")), True)
check("composer", worker.download_failed(failed_step("9.1   curl error 28 while downloading https://repo.packagist.org/packages.json: timed out")), True)
check("docker image", worker.download_failed("ERROR: failed to build: failed to solve: node:22-alpine: failed to resolve source metadata: net/http: TLS handshake timeout"), True)
print("--- the user's app, not a download")
check("code error", worker.download_failed(failed_step('5.0 Could not resolve "./Button" from "src/App.jsx"')), False)
check("the app's own API is down while building", worker.download_failed(failed_step("8.0 TypeError: fetch failed", "8.0 cause: Error: connect ETIMEDOUT 10.0.0.1:443")), False)
check("package that doesn't exist", worker.download_failed(failed_step("3.0 npm error code E404")), False)
check("wrong image version", worker.download_failed("ERROR: failed to build: failed to solve: python:3.99-slim: docker.io/library/python:3.99-slim: not found"), False)
check("earlier download trouble that recovered", worker.download_failed("#8 " + APT + "\n" + failed_step("5.0 SyntaxError: Unexpected token")), False)

print("--- a whole deployment")
import shutil, tempfile, zipfile
from types import SimpleNamespace
zip_path = os.path.join(tempfile.mkdtemp(), "a.zip")
with zipfile.ZipFile(zip_path, "w") as z:
    z.writestr("index.html", "<h1>hi</h1>")
asked = []
worker.fix_and_rebuild = lambda *a, **k: (asked.append(1), {"ok": False, "reason": "test"})[1]
worker.can_auto_fix = lambda *a: True
sent = []
progress = SimpleNamespace(log=lambda text, level=None: sent.append((text, level)), set_stage=lambda stage: None, flush=lambda: None, set_database=lambda *a: None)
def deploy(log):
    worker.build = lambda *a, **k: {"ok": False, "logs": log}
    folder = worker.unpack_upload(zip_path)
    try:
        return worker.deploy_one_app(folder, worker.inspect(zip_path)[0], "test", {}, lambda text: None, progress)
    finally:
        shutil.rmtree(folder, ignore_errors=True)
r = deploy(failed_step(APT))
check("download: reason and steps", (r["success"], r["reason"], r["next_steps"]), (False, worker.DOWNLOAD_REASON, worker.DOWNLOAD_STEPS))
check("download: the LLM isn't asked", asked, [])
check("download: the log's last line says so", sent[-1], ("A download failed. This is on our side, not your code.", "error"))
r = deploy(failed_step("5.0 SyntaxError: Unexpected token"))
check("code error: auto-fix still runs", (len(asked), r["reason"]), (1, None))

print(); print(sum(results), "of", len(results), "passed")
sys.exit(0 if all(results) else 1)
