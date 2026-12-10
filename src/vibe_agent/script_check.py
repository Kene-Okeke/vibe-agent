# NEW (script check): when an app starts and stops right away, ask the LLM whether it is a web app at all.
# Some folders are scripts that run once and exit (data science, a bot's research, a one-off tool).
# The inspector already leaves out the obvious ones (a Python folder with no web framework inside
# another app). This is for the unclear ones: deploying a script can only ever fail, so we skip it
# instead of showing "Your app stopped right away".
import os
import re

MAX_FILES_LISTED = 150
MAX_CODE_CHARACTERS = 3000
MAX_LOG_LINES = 40
CODE_ENDINGS = (".py", ".js", ".mjs", ".cjs", ".ts", ".php", ".rb", ".go")


def files_in_crash(logs: str) -> list[str]:
    # Python: File "/app/05_verify.py", line 12   Node: at /app/server.js:10:5
    names = re.findall(r'File "/app/([^"]+)"', logs) + re.findall(r"/app/([\w./-]+\.(?:js|mjs|cjs|ts)):\d+", logs)
    result = []
    for name in names:
        if name not in result and not name.startswith(("usr/", "node_modules/")) and "site-packages" not in name:
            result.append(name)
    return result[:2]


def read_code(app_folder: str, name: str) -> str | None:
    # only code files, never .env or anything outside the app's folder
    if not name.endswith(CODE_ENDINGS) or ".." in name.split("/"):
        return None
    path = os.path.join(app_folder, name)
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as file:
        return file.read(MAX_CODE_CHARACTERS)


def build_prompt(files: list[str], marker_files: dict[str, str], code: dict[str, str], logs: str) -> str:
    parts = [
        "A user uploaded a project to a hosting service that runs websites and APIs: programs that keep",
        "running and answer web requests. This folder was deployed, started, and stopped right away.",
        "Decide what the folder is:",
        '- "web_app": a website, API or web server meant to keep running (it crashed because of a bug or setting)',
        '- "script": something that runs once and exits, like a data or research script, a scheduled job,',
        "  a command-line tool or a notebook. Hosting it as a website can never work.",
        "Only answer script when you are sure. If it could be a web app, answer web_app.",
        'Reply with JSON only: {"kind": "web_app" or "script", "reason": "one short sentence for a non-technical user"}',
        "",
        "Files in the folder:",
        "\n".join(files[:MAX_FILES_LISTED]),
    ]
    for name, text in marker_files.items():
        parts += ["", "== " + name + " ==", text[:MAX_CODE_CHARACTERS]]
    for name, text in code.items():
        parts += ["", "== " + name + " (the file that crashed) ==", text]
    parts += ["", "== Last lines it printed ==", "\n".join(logs.strip().splitlines()[-MAX_LOG_LINES:])]
    return "\n".join(parts)


def read_answer(answer: dict) -> str | None:
    # the reason to show when it is a script, None when it is (or may be) a web app
    if not isinstance(answer, dict) or answer.get("kind") != "script":
        return None
    reason = answer.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        reason = "This folder looks like a script that runs once and stops, not a website."
    return reason.strip()[:200]


def looks_like_script(app_folder: str, files: list[str], marker_files: dict[str, str], logs: str, ask) -> str | None:
    # ask is vibe_agent.llm.ask_llm (passed in, so tests can use a fake one)
    code = {}
    for name in files_in_crash(logs):
        text = read_code(app_folder, name)
        if text is not None:
            code[name] = text
    try:
        return read_answer(ask(build_prompt(files, marker_files, code, logs)))
    except Exception as error:        # no answer means we keep the normal failure
        print("   script check failed:", error)
        return None
