# NEW (managed databases): the "database" stage, which creates the app's tables once its container is running
from vibe_agent.builder.builder import build_image_streaming

MIGRATION_TIMEOUT_SECONDS = 300


# NEW (managed databases): runs Laravel's migrations inside the running app, and sends each line of output to on_line
def run_laravel_migrations(container_id: str, on_line, timeout_seconds: int = MIGRATION_TIMEOUT_SECONDS) -> dict:
    command = [
        "docker", "exec",
        # the app may still be writing its settings cache as it starts, so point this command at a cache
        # file that doesn't exist. It then reads the container's settings directly
        "-e", "APP_CONFIG_CACHE=/tmp/vibe-deploy-no-config-cache.php",
        container_id, "php", "artisan", "migrate", "--force", "--no-interaction", "--no-ansi",
    ]
    result = build_image_streaming(command, None, timeout_seconds, on_line)
    # build_image_streaming was written for builds, so its timeout message says "Build"
    logs = result["logs"].replace("Build took longer than", "Migrations took longer than")
    if logs != result["logs"]:
        on_line(logs.splitlines()[-1])
    return {"ok": result["ok"], "logs": logs}


# NEW (non-Laravel databases): runs the app's own migration tool (Prisma, Alembic, Flask-Migrate) inside the running app
def run_app_migrations(container_id: str, command: list[str], on_line, timeout_seconds: int = MIGRATION_TIMEOUT_SECONDS) -> dict:
    result = build_image_streaming(["docker", "exec", container_id] + command, None, timeout_seconds, on_line)
    logs = result["logs"].replace("Build took longer than", "Migrations took longer than")
    if logs != result["logs"]:
        on_line(logs.splitlines()[-1])
    return {"ok": result["ok"], "logs": logs}
