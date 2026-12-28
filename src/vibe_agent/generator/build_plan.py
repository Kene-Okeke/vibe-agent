import re
from typing import Literal
from pydantic import BaseModel, Field, field_validator


class BuildPlan(BaseModel):
    """
    The generator's decision on how to build one service.
    """
    framework: Literal["next", "vite", "node-server", "fastapi", "flask", "static", "laravel", "angular"]
    runtime_version: str | None = None

    # SECURITY: every one of these strings is pasted into the Dockerfile text (render.py). A newline in any of
    # them would start a brand-new Dockerfile instruction, so a value taken from the user's project (.nvmrc,
    # .python-version, vite.config outDir) or returned by the LLM could inject "RUN <anything>" or
    # "COPY --from=<another image>". These validators run for every BuildPlan, including the one rebuilt from an
    # auto-fix (apply.py calls model_validate), so they are the single chokepoint that stops Dockerfile injection.
    @field_validator("install_command", "build_command", "start_command", "output_dir")
    @classmethod
    def _no_newline(cls, value):
        if value is not None and ("\n" in value or "\r" in value):
            raise ValueError("value cannot contain a newline (Dockerfile injection)")
        return value

    @field_validator("runtime_version")
    @classmethod
    def _version_shape(cls, value):
        # a runtime version is a short token like 22, 20.11.1, 3.12, 8.3, 1, or lts/hydrogen. No whitespace,
        # no shell metacharacters: those only appear in an injection attempt
        if value is not None and not re.fullmatch(r"[A-Za-z0-9._/-]{1,40}", value):
            raise ValueError(f"unsafe runtime version: {value!r}")
        return value
    package_manager: Literal["npm", "pnpm", "yarn", "bun", "pip", "uv", "poetry", "composer"] | None = None
    has_lockfile: bool = False
    install_command: str | None = None
    build_command: str | None = None
    start_command: str | None = None
    output_dir: str | None = None
    port: int = Field(ge=1, le=65535)
    confidence: Literal["high", "medium", "low"]