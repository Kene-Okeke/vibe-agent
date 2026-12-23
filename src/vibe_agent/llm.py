import json
import os
import anthropic
from dotenv import load_dotenv, find_dotenv
from google import genai
from google.genai import types

load_dotenv(find_dotenv(usecwd=True))   # read .env so os.getenv can find GEMINI_API_KEY and ANTHROPIC_API_KEY

MODEL = "gemini-3.6-flash"
LLM_TIMEOUT_MS = 120_000   # free tier is slow; drop to ~20_000 on a paid plan

# NEW (Claude fallback): when Gemini fails (busy, down, timed out, or a reply that isn't JSON),
# we ask Claude the same question, so a build never fails just because Gemini is unavailable
CLAUDE_MODEL = "claude-opus-5-6"
CLAUDE_TIMEOUT_SECONDS = 120
CLAUDE_SYSTEM = "Reply with one JSON object and nothing else: no code fences, no text before or after it."


def has_llm() -> bool:
    # NEW (Claude fallback): either key is enough to ask an LLM
    return bool(os.getenv("GEMINI_API_KEY") or os.getenv("ANTHROPIC_API_KEY"))


def ask_gemini(prompt: str) -> dict:
    # connect to Gemini with the key from .env, and give up if it takes too long
    client = genai.Client(
        api_key=os.getenv("GEMINI_API_KEY"),
        http_options=types.HttpOptions(timeout=LLM_TIMEOUT_MS),
    )

    # send the prompt, wait for the reply
    response = client.models.generate_content(
        model=MODEL,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            temperature=0,
            thinking_config=types.ThinkingConfig(thinking_level="low"),   # simple question: don't overthink
        ),
    )

    # turn the reply text into a Python dict
    try:
        return json.loads(response.text)
    except json.JSONDecodeError:
        return {}


def read_json_object(text: str) -> dict:
    # NEW (Claude fallback): the JSON object in a reply, even if it came wrapped in ```json fences
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end < start:
        raise ValueError("Claude's reply had no JSON object")
    reply = json.loads(text[start:end + 1])
    if not isinstance(reply, dict):
        raise ValueError("Claude's reply wasn't a JSON object")
    return reply


def ask_claude(prompt: str) -> dict:
    # NEW (Claude fallback): same question to Claude. The SDK retries busy/overloaded errors itself
    client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"), timeout=CLAUDE_TIMEOUT_SECONDS)
    response = client.beta.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=16000,
        system=CLAUDE_SYSTEM,
        messages=[{"role": "user", "content": prompt}],
        output_config={"effort": "medium"},
        # if Claude declines for safety reasons, the API retries on a fallback model in the same call
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if response.stop_reason == "refusal":
        raise ValueError("Claude declined to answer")
    if response.stop_reason == "max_tokens":
        raise ValueError("Claude's reply was cut off")
    text = "".join(block.text for block in response.content if block.type == "text")
    return read_json_object(text)


def ask_llm(prompt: str) -> dict:
    # CHANGED (Claude fallback): Gemini first (free), then Claude. Raises only when neither answered
    problems = []
    if os.getenv("GEMINI_API_KEY"):
        try:
            reply = ask_gemini(prompt)
            if reply:
                return reply
            problems.append("Gemini's reply wasn't JSON")
        except Exception as error:
            problems.append("Gemini: " + str(error))
        print("   Gemini didn't answer (" + problems[-1] + ")" + (", asking Claude" if os.getenv("ANTHROPIC_API_KEY") else ""))

    if os.getenv("ANTHROPIC_API_KEY"):
        try:
            return ask_claude(prompt)
        except Exception as error:
            problems.append("Claude: " + str(error))

    if not problems:
        raise RuntimeError("no LLM key: set GEMINI_API_KEY or ANTHROPIC_API_KEY")
    if problems == ["Gemini's reply wasn't JSON"]:
        return {}       # same as before when there's no Claude key: callers treat {} as no answer
    raise RuntimeError("; ".join(problems))
