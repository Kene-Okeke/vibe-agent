"""Code changes the user has to approve.

- propose: check a fix from the LLM, and turn it into what the page shows
- apply: put the changes the user approved into the unpacked copy of their ZIP (never the ZIP itself)
"""
import re

from vibe_agent.fixer.apply import apply_code_edits, edited_texts
from vibe_agent.fixer.check import check_fix
from vibe_agent.fixer.files import pick_relevant_files
from vibe_agent.fixer.fix_suggestion import FixSuggestion
from vibe_agent.fixer.prompt import build_fix_prompt
from vibe_agent.fixer.suggest import suggest_fix
from vibe_agent.generator.build_plan import BuildPlan
from vibe_agent.manifest import Manifest

SUGGEST_ATTEMPTS = 2

# PHP printed something (often an empty line before <?php) before Laravel could answer.
# every page is then broken, but the answer is still "200 OK"
EARLY_OUTPUT = re.compile(r"headers already sent by \(output started at /app/([^:)\n]+):(\d+)\)")


def find_early_output(logs: str) -> tuple[str, str] | None:
    # (file, line number) of what printed too early, e.g. ("routes/api.php", "1")
    match = EARLY_OUTPUT.search(logs)
    if match is None:
        return None
    return match.group(1), match.group(2)


def to_proposal(folder: str, manifest: Manifest, fix: FixSuggestion) -> dict | None:
    # try the edits without saving them: we never ask about a change that wouldn't work
    try:
        if not fix.edits or edited_texts(folder, fix) == {}:
            return None
    except (ValueError, OSError):
        return None
    return {
        "folder": manifest.folder,
        "explanation": fix.explanation,
        "edits": [edit.model_dump() for edit in fix.edits],
    }


def propose_code_fix(folder: str, manifest: Manifest, plan: BuildPlan, log: str, clean) -> dict | None:
    # asks the LLM to fix an app that built but doesn't work. Nothing is changed here.
    # clean hides the user's values before anything goes to the LLM
    log = clean(log)
    contents = {}
    for path in pick_relevant_files(log, manifest.files):
        try:
            with open(folder + "/" + path) as file:
                contents[path] = file.read()
        except (ValueError, OSError):
            continue                     # not text, or not there
    prompt = clean(build_fix_prompt("running the app (it built and started, but its pages are broken)",
                                    log, plan, manifest.files, contents))
    for attempt in range(SUGGEST_ATTEMPTS):
        try:
            fix = suggest_fix(prompt)
            check_fix(fix, manifest.files, contents)
        except Exception as error:       # a bad answer or no answer: the deploy still ends with a clear reason
            print("   no safe code fix:", error)
            continue
        proposal = to_proposal(folder, manifest, fix)
        if proposal is not None:
            return proposal
    return None


def apply_approved_fixes(folder: str, manifest: Manifest, fixes: list[dict]) -> None:
    # raises ValueError if a change no longer fits the code exactly
    for saved in fixes:
        fix = FixSuggestion(kind="code", explanation=saved["explanation"], edits=saved["edits"])
        contents = {}
        for edit in fix.edits:
            if edit.file in manifest.files:      # check_fix refuses the others
                with open(folder + "/" + edit.file) as file:
                    contents[edit.file] = file.read()
        check_fix(fix, manifest.files, contents)
        for path, text in apply_code_edits(folder, fix).items():
            if path in manifest.marker_files:
                manifest.marker_files[path] = text      # e.g. package.json: the build plan reads this
