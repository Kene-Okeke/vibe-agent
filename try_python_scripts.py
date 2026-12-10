# Checks that a folder of Python scripts inside another app is left out, and real Python web apps are kept.
# Run from vibe-agent/: PYTHONPATH=src uv run python try_python_scripts.py
import os
import tempfile
import zipfile

from vibe_agent.inspector.inspector import inspect, package_names

passed = 0
failed = 0


def check(label, actual, expected):
    global passed, failed
    if actual == expected:
        passed += 1
        print("PASS", label)
    else:
        failed += 1
        print("FAIL", label, "got", actual, "expected", expected)


def apps_in(files: dict) -> list:
    folder = tempfile.mkdtemp()
    path = os.path.join(folder, "test.zip")
    with zipfile.ZipFile(path, "w") as zip_file:
        for name, text in files.items():
            zip_file.writestr(name, text)
    return sorted((manifest.folder, manifest.app_type) for manifest in inspect(path))


NEXT = {"shop/package.json": '{"dependencies": {"next": "15"}}', "shop/app/page.tsx": "x"}

# the fxbot case: numpy + scikit-learn scripts inside a Next.js app
check("research scripts inside a Node app are left out",
      apps_in({**NEXT, "shop/research/requirements.txt": "numpy>=2.0\nscikit-learn>=1.5\n", "shop/research/01.py": "x"}),
      [("shop/", "node")])

# a real Python API inside the same folder is kept
check("Flask API inside a Node app is kept",
      apps_in({**NEXT, "shop/api/requirements.txt": "Flask>=3.0\nnumpy\n", "shop/api/app.py": "x"}),
      [("shop/", "node"), ("shop/api/", "python")])

check("FastAPI in pyproject.toml is kept",
      apps_in({**NEXT, "shop/api/pyproject.toml": '[project]\ndependencies = [\n  "fastapi>=0.110",\n  "uvicorn[standard]",\n]\n'}),
      [("shop/", "node"), ("shop/api/", "python")])

check("a flask- extension counts as web",
      apps_in({**NEXT, "shop/api/requirements.txt": "flask-cors==4.0\n"}),
      [("shop/", "node"), ("shop/api/", "python")])

check("Streamlit app is kept",
      apps_in({**NEXT, "shop/dash/requirements.txt": "streamlit\npandas\n"}),
      [("shop/", "node"), ("shop/dash/", "python")])

# side by side (not inside another app): unchanged, even without a web package
check("scripts folder next to (not inside) a Node app is kept",
      apps_in({"web/package.json": "{}", "tools/requirements.txt": "numpy\n"}),
      [("tools/", "python"), ("web/", "node")])

check("a Python-only ZIP is kept",
      apps_in({"bot/requirements.txt": "numpy\n", "bot/main.py": "x"}),
      [("bot/", "python")])

# a Python app at the top with research inside it: the research folder is left out, the app is kept
check("scripts inside a Python web app are left out",
      apps_in({"requirements.txt": "django\n", "manage.py": "x", "notebooks/requirements.txt": "jupyter\nnumpy\n"}),
      [("", "python")])

check("package names are read from many styles",
      package_names('# comment\nFlask>=3\n  "uvicorn[standard]",\nscikit_learn==1.5\n\n-r base.txt\n'),
      ["flask", "uvicorn", "scikit-learn"])

print(f"\n{passed} passed, {failed} failed")
