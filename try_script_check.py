# Checks the script check: a folder that is a script (runs once, exits) is skipped, not failed.
# Uses a fake LLM, so no key is needed. Run from vibe-agent/: PYTHONPATH=src uv run python try_script_check.py
import os
import tempfile

os.environ["API_URL"] = "http://127.0.0.1:1"      # nothing listens here, so a real request can't get through
os.environ["WORKER_TOKEN"] = "test"

import worker
from vibe_agent.manifest import Manifest
from vibe_agent.script_check import files_in_crash, looks_like_script, read_answer, read_code

passed = 0
failed = 0


def check(label, actual, expected):
    global passed, failed
    if actual == expected:
        passed += 1
        print("PASS", label)
    else:
        failed += 1
        print("FAIL", label, "got", repr(actual), "expected", repr(expected))


PYTHON_CRASH = '''Traceback (most recent call last):
  File "/app/05_verify.py", line 12, in <module>
  File "/usr/local/lib/python3.12/site-packages/numpy/x.py", line 3
FileNotFoundError: [Errno 2] No such file or directory: './data/labelled.json'
'''
NODE_CRASH = "Error: boom\n    at main (/app/src/run.js:10:5)\n    at /app/node_modules/x/index.js:1:1\n"

check("finds the Python file that crashed", files_in_crash(PYTHON_CRASH), ["05_verify.py"])
check("finds the Node file, not node_modules", files_in_crash(NODE_CRASH), ["src/run.js"])
check("nothing to find", files_in_crash("Killed"), [])

folder = tempfile.mkdtemp()
with open(os.path.join(folder, "05_verify.py"), "w") as file:
    file.write("import json\nrows = json.load(open('./data/labelled.json'))\nprint(len(rows))\n")
with open(os.path.join(folder, ".env"), "w") as file:
    file.write("SECRET=abc\n")
check("reads a code file", read_code(folder, "05_verify.py").startswith("import json"), True)
check("never reads .env", read_code(folder, ".env"), None)
check("never leaves the folder", read_code(folder, "../etc/passwd.py"), None)
check("missing file", read_code(folder, "nope.py"), None)

check("script answer", read_answer({"kind": "script", "reason": "It's a research script."}), "It's a research script.")
check("web app answer", read_answer({"kind": "web_app", "reason": "x"}), None)
check("empty answer", read_answer({}), None)
check("odd answer", read_answer(["script"]), None)
check("script with no reason gets ours", read_answer({"kind": "script"}).startswith("This folder looks like a script"), True)

prompts = []


def fake_script(prompt):
    prompts.append(prompt)
    return {"kind": "script", "reason": "This is a research script that runs once."}


def fake_crash(prompt):
    raise TimeoutError("slow")


reason = looks_like_script(folder, ["research/05_verify.py"], {"requirements.txt": "numpy\n"}, PYTHON_CRASH, fake_script)
check("script is spotted", reason, "This is a research script that runs once.")
check("prompt has the crashed file", "labelled.json'))" in prompts[0], True)
check("prompt has requirements", "numpy" in prompts[0], True)
check("prompt never has .env", "SECRET=abc" in prompts[0], False)
check("LLM error keeps the normal failure", looks_like_script(folder, [], {}, PYTHON_CRASH, fake_crash), None)


# deploy_all_apps: one web app + one script -> live, the script skipped and not sent as a service
class FakeProgress:
    def __init__(self):
        self.lines = []

    def set_stage(self, stage):
        pass

    def log(self, text, level="info"):
        self.lines.append((level, text))


def manifest(folder):
    return Manifest(folder=folder, markers=[], marker_files={}, files=[], app_type="node")


def run_all(outcomes):
    worker.inspect = lambda path: [manifest(folder) for folder in outcomes]
    worker.unpack_upload = lambda path: tempfile.mkdtemp()
    worker.apply_approved = lambda *args: None
    worker.plan_connection = lambda *args: (None, None, None)
    worker.give_public_address = lambda service, *args: service
    worker.deploy_one_app = lambda unpacked, m, *args, **kwargs: dict(outcomes[m.folder], folder=m.folder, logs="")
    progress = FakeProgress()
    result = worker.deploy_all_apps({"deployment_id": 1}, "x.zip", {}, lambda text: None, progress)
    return result, progress


WEB = {"success": True, "url": "http://web", "container_id": "c1"}
SCRIPT = {"success": False, "skipped": True, "url": None, "reason": "This is a research script.", "next_steps": []}
BROKEN = {"success": False, "url": None, "reason": "Your app started but stopped right away.", "next_steps": []}

result, progress = run_all({"fxbot/": WEB, "fxbot/research/": SCRIPT})
check("web app + script: live", result["success"], True)
check("web app + script: only the web app is a service", [service["folder"] for service in result["services"]], ["fxbot/"])
check("web app + script: says it skipped", ("warn", "Skipped fxbot/research/: This is a research script.") in progress.lines, True)

result, progress = run_all({"bot/": SCRIPT})
check("only a script: failed", result["success"], False)
check("only a script: plain reason", result["reason"], "This is a research script. We host websites and APIs that keep running.")
check("only a script: no services", result["services"], [])

result, progress = run_all({"web/": WEB, "api/": BROKEN})
check("a real failure still fails", (result["success"], result["reason"]), (False, "Your app started but stopped right away."))

print(f"\n{passed} passed, {failed} failed")
