# Claude fallback: Gemini first, Claude when Gemini fails. Uses fake replies, so no keys or money needed
import os
from types import SimpleNamespace
from vibe_agent import llm
from vibe_agent.fixer import suggest

passed = failed = 0
def check(name, ok):
    global passed, failed
    passed, failed = passed + ok, failed + (not ok)
    print(("✅ " if ok else "❌ ") + name)

def keys(gemini, claude):
    for name, on in [("GEMINI_API_KEY", gemini), ("ANTHROPIC_API_KEY", claude)]:
        if on:
            os.environ[name] = "test-key"
        else:
            os.environ.pop(name, None)

calls = []
def fake_gemini(result):
    def ask(prompt):
        calls.append("gemini")
        if isinstance(result, Exception):
            raise result
        return result
    return ask
def fake_claude(result):
    def ask(prompt):
        calls.append("claude")
        if isinstance(result, Exception):
            raise result
        return result
    return ask

def run(gemini, claude, gemini_says, claude_says):
    calls.clear()
    keys(gemini, claude)
    llm.ask_gemini, llm.ask_claude = fake_gemini(gemini_says), fake_claude(claude_says)
    try:
        return llm.ask_llm("question")
    except Exception as error:
        return error

busy = RuntimeError("503 UNAVAILABLE. The model is overloaded.")

# --- which model answers ---
r = run(True, True, {"a": 1}, {"b": 2})
check("Gemini answers: Claude isn't asked", r == {"a": 1} and calls == ["gemini"])
r = run(True, True, busy, {"b": 2})
check("Gemini busy (503): Claude answers", r == {"b": 2} and calls == ["gemini", "claude"])
r = run(True, True, {}, {"b": 2})
check("Gemini reply isn't JSON: Claude answers", r == {"b": 2} and calls == ["gemini", "claude"])
r = run(False, True, {"a": 1}, {"b": 2})
check("only a Claude key: Gemini isn't tried", r == {"b": 2} and calls == ["claude"])
r = run(True, False, busy, {"b": 2})
check("no Claude key: Gemini's error is raised as before", isinstance(r, RuntimeError) and "503" in str(r) and calls == ["gemini"])
r = run(True, False, {}, {"b": 2})
check("no Claude key, Gemini not JSON: {} as before", r == {})
r = run(True, True, busy, RuntimeError("529 overloaded"))
check("both fail: the error names both", isinstance(r, RuntimeError) and "Gemini: 503" in str(r) and "Claude: 529" in str(r))
r = run(False, False, {"a": 1}, {"b": 2})
check("no keys: says so", isinstance(r, RuntimeError) and "no LLM key" in str(r) and calls == [])

# --- the worker's switches ---
keys(False, True)
check("has_llm with only a Claude key", llm.has_llm())
keys(False, False)
check("has_llm with no keys is False", not llm.has_llm())

# --- reading Claude's text ---
check("plain JSON", llm.read_json_object('{"kind": "config"}') == {"kind": "config"})
check("JSON in ```json fences", llm.read_json_object('```json\n{"kind": "code"}\n```') == {"kind": "code"})
for bad in ["sorry, no idea", "[1, 2]"]:
    try:
        llm.read_json_object(bad)
        check("rejects " + repr(bad), False)
    except ValueError:
        check("rejects " + repr(bad), True)

# --- the request we send to Claude (fake SDK client) ---
sent, client_args = {}, {}
def fake_client(reply_text, stop_reason="end_turn"):
    class FakeMessages:
        def create(self, **kwargs):
            sent.clear()
            sent.update(kwargs)
            return SimpleNamespace(stop_reason=stop_reason, content=[
                SimpleNamespace(type="thinking", thinking=""),
                SimpleNamespace(type="text", text=reply_text),
            ])
    class FakeAnthropic:
        def __init__(self, **kwargs):
            client_args.clear(); client_args.update(kwargs)
            self.beta = SimpleNamespace(messages=FakeMessages())
    return FakeAnthropic

import importlib
importlib.reload(llm)          # back to the real ask_gemini / ask_claude
keys(True, True)
real_sdk = llm.anthropic.Anthropic
llm.anthropic.Anthropic = fake_client('{"start_command": "node server.js"}')
reply = llm.ask_claude("What starts this app?")
check("ask_claude reads the text block, skips thinking", reply == {"start_command": "node server.js"})
check("model is " + llm.CLAUDE_MODEL, sent.get("model") == "claude-opus-5-6")
check("prompt sent as the user message", sent.get("messages") == [{"role": "user", "content": "What starts this app?"}])
check("asks for JSON only", "JSON object" in sent.get("system", ""))
check("refusal fallback on", sent.get("fallbacks") == "default" and sent.get("betas") == ["server-side-fallback-2026-07-01"])
check("timeout set", client_args.get("timeout") == 120)
llm.anthropic.Anthropic = fake_client("", stop_reason="refusal")
try:
    llm.ask_claude("x")
    check("refusal raises", False)
except ValueError:
    check("refusal raises", True)

# --- a real fix suggestion when Gemini is busy ---
def busy_gemini(prompt):
    raise busy
llm.ask_gemini = busy_gemini
llm.anthropic.Anthropic = fake_client('```json\n{"kind": "code", "explanation": "App.tsx imports ./Header but the file is header.tsx.", '
                                      '"edits": [{"file": "src/App.tsx", "find": "./Header", "replace": "./header"}], "settings": null}\n```')
suggest.ask_llm = llm.ask_llm
fix = suggest.suggest_fix("the build failed")
check("suggest_fix gets Claude's fix when Gemini is busy", fix.kind == "code" and fix.edits[0].file == "src/App.tsx")
llm.anthropic.Anthropic = real_sdk

print(f"\n{passed}/{passed + failed} passed")
