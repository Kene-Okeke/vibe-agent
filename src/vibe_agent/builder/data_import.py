# load the user's data export (a .sql file in their ZIP) into the database we created for them,
# so an app whose pages expect data (categories, products...) works on its first deploy.
# Only into an empty database: data that is already there is never touched
import os
import re
import subprocess

MAX_EXPORT_BYTES = 50 * 1024 * 1024
IMPORT_TIMEOUT_SECONDS = 300
FOLDERS_TO_SKIP = {"vendor", "node_modules", "storage", ".git", "tests"}
MANAGED_DATABASE_NAME = r"proj_[0-9]+_[0-9a-f]{8}"     # the names the backend gives the databases it makes
STATEMENT_SEPARATOR = "\0"


def is_managed_database(env: dict[str, str]) -> bool:
    return re.fullmatch(MANAGED_DATABASE_NAME, env.get("DB_DATABASE", "")) is not None


def find_database_export(app_folder: str) -> str | None:
    # the .sql file with tables or data in it, closest to the app's own folder (bigger wins on a tie)
    found = []
    for root, folders, files in os.walk(app_folder):
        folders[:] = [name for name in folders if name not in FOLDERS_TO_SKIP]
        depth = os.path.relpath(root, app_folder).count(os.sep)
        for name in files:
            if not name.lower().endswith(".sql"):
                continue
            path = os.path.join(root, name)
            size = os.path.getsize(path)
            if size == 0 or size > MAX_EXPORT_BYTES:
                continue
            with open(path, errors="replace") as file:
                text = file.read()
            if "CREATE TABLE" in text.upper() or "INSERT INTO" in text.upper():
                found.append((depth, -size, path))
    if not found:
        return None
    return sorted(found)[0][2]


def split_statements(text: str) -> list[str]:
    # one SQL statement per item. A ; only ends a statement outside quotes and comments
    statements = []
    current = []
    quote = None
    index = 0
    while index < len(text):
        char = text[index]
        current.append(char)
        if quote is not None:
            if char == "\\" and quote != "`" and index + 1 < len(text):
                current.append(text[index + 1])        # an escaped character, like \' inside a string
                index += 1
            elif char == quote:
                quote = None
        elif char in "'\"`":
            quote = char
        elif char == "-" and text.startswith("--", index) or char == "#":
            end = text.find("\n", index)
            end = len(text) if end == -1 else end
            current.pop()                              # a comment to the end of the line: drop it
            index = end
            continue
        elif char == "/" and text.startswith("/*", index):
            end = text.find("*/", index + 2)
            end = len(text) if end == -1 else end + 2
            current.append(text[index + 1:end])        # keep it: /*!40101 SET ... */ is a real statement
            index = end
            continue
        elif char == ";":
            statements.append("".join(current[:-1]).strip())
            current = []
        index += 1
    statements.append("".join(current).strip())
    return [statement for statement in statements if statement]


def usable_statements(text: str) -> list[str] | None:
    # None when the export can't be loaded safely (stored procedures need DELIMITER, which isn't SQL)
    if re.search(r"^\s*DELIMITER\b", text, re.IGNORECASE | re.MULTILINE):
        return None
    result = []
    for statement in split_statements(text):
        # the export may name the database it came from. Ours has another name, and the app's
        # user may only use its own database, so those lines are left out
        if re.match(r"(CREATE\s+DATABASE|USE\s)", statement, re.IGNORECASE):
            continue
        result.append(statement)
    return result


# runs inside the app's container with Laravel's own database connection, reading the statements from stdin.
# Prints HAS_DATA (left alone), IMPORTED, or FAILED: with the error
LARAVEL_IMPORT_SCRIPT = r'''
require "vendor/autoload.php";
$app = require "bootstrap/app.php";
$app->make(Illuminate\Contracts\Console\Kernel::class)->bootstrap();
$pdo = Illuminate\Support\Facades\DB::connection()->getPdo();
'''

IMPORT_SCRIPT = r'''
$pdo->setAttribute(PDO::ATTR_ERRMODE, PDO::ERRMODE_EXCEPTION);
function quoted($name) { return "`" . str_replace("`", "``", $name) . "`"; }
function drop_all($pdo) {
    $pdo->exec("SET FOREIGN_KEY_CHECKS=0");
    foreach ($pdo->query("SHOW FULL TABLES")->fetchAll(PDO::FETCH_NUM) as $row) {
        $pdo->exec(($row[1] === "VIEW" ? "DROP VIEW " : "DROP TABLE ") . quoted($row[0]));
    }
    $pdo->exec("SET FOREIGN_KEY_CHECKS=1");
}
foreach ($pdo->query("SHOW TABLES")->fetchAll(PDO::FETCH_COLUMN) as $table) {
    if ($table === "migrations") continue;
    if ($pdo->query("SELECT 1 FROM " . quoted($table) . " LIMIT 1")->fetchColumn() !== false) {
        echo "HAS_DATA\n";
        exit(0);
    }
}
drop_all($pdo);          // only empty tables, from an earlier deploy. The export makes its own
$number = 0;
try {
    foreach (explode("\0", stream_get_contents(STDIN)) as $statement) {
        $number++;
        $pdo->exec($statement);
    }
    $pdo->exec("SET FOREIGN_KEY_CHECKS=1");
} catch (Throwable $error) {
    $message = substr($error->getMessage(), 0, 200);
    try { drop_all($pdo); } catch (Throwable $ignored) {}    // back to empty, so migrations can still run
    echo "FAILED: statement " . $number . ": " . $message . "\n";
    exit(0);
}
echo "IMPORTED " . $number . "\n";
'''


def import_into_laravel(container_id: str, export_path: str) -> dict:
    # {"status": "imported" | "has_data" | "failed", "message": text}
    with open(export_path, errors="replace") as file:
        statements = usable_statements(file.read())
    if statements is None:
        return {"status": "failed", "message": "it uses DELIMITER (stored procedures), which we can't load yet"}
    if not statements:
        return {"status": "failed", "message": "it has no SQL statements"}
    command = [
        "docker", "exec", "-i",
        # same as the migrations: read the container's settings directly, not a half-written cache
        "-e", "APP_CONFIG_CACHE=/tmp/vibe-deploy-no-config-cache.php",
        container_id, "php", "-r", LARAVEL_IMPORT_SCRIPT + IMPORT_SCRIPT,
    ]
    try:
        result = subprocess.run(command, input=STATEMENT_SEPARATOR.join(statements), capture_output=True,
                                text=True, timeout=IMPORT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        return {"status": "failed", "message": "it took longer than " + str(IMPORT_TIMEOUT_SECONDS) + " seconds"}
    output = result.stdout.strip().splitlines()
    last = output[-1] if output else (result.stderr.strip().splitlines() or ["no output"])[-1]
    if last.startswith("IMPORTED"):
        return {"status": "imported", "message": ""}
    if last == "HAS_DATA":
        return {"status": "has_data", "message": ""}
    return {"status": "failed", "message": last.removeprefix("FAILED: ")[:300]}
