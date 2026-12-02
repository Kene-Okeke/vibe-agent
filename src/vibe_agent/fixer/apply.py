from pathlib import Path
from vibe_agent.generator.build_plan import BuildPlan
from vibe_agent.fixer.fix_suggestion import FixSuggestion


def apply_plan_changes(plan: BuildPlan, fix: FixSuggestion) -> BuildPlan:
    # the current plan as a dict, with the fix's changes pasted over it
    updated = plan.model_dump() | fix.plan_changes

    # the AI changed our plan, so we're no longer fully sure
    updated["confidence"] = "medium"

    # build a NEW plan: pydantic re-checks every value
    return BuildPlan.model_validate(updated)


def edited_texts(source_folder: str, fix: FixSuggestion) -> dict[str, str]:
    # every edited file's new text, IN MEMORY only. raises ValueError if an edit doesn't fit
    new_texts = {}
    for edit in fix.edits:
        path = Path(source_folder) / edit.file
        text = new_texts.get(edit.file, path.read_text())

        if text.count(edit.find) != 1:
            raise ValueError(f"'find' no longer matches exactly once in {edit.file}")

        if edit.find == edit.replace:
            raise ValueError(f"The edit to {edit.file} changes nothing")

        new_texts[edit.file] = text.replace(edit.find, edit.replace, 1)
    return new_texts


def apply_code_edits(source_folder: str, fix: FixSuggestion) -> dict[str, str]:
    # only if EVERY edit works, write the files to disk
    new_texts = edited_texts(source_folder, fix)
    for file, text in new_texts.items():
        path = Path(source_folder) / file
        # read_text() turns Windows line endings into \n, so put them back: only change what the edit says
        newline = "\r\n" if b"\r\n" in path.read_bytes() else "\n"
        path.write_text(text, newline=newline)
    return new_texts
