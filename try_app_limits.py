# NEW (security): user apps run with memory/CPU/process limits, and connected apps only reach apps in their own project
import json
import os
import subprocess
import tempfile

from vibe_agent.builder.builder import run, remove_container

results = []
def check(name, got, want):
    ok = got == want; results.append(ok); print(("PASS " if ok else "FAIL ") + name, "->", got)

def image(tag, dockerfile, files):
    folder = tempfile.mkdtemp()
    for name, text in files.items():
        open(os.path.join(folder, name), "w").write(text)
    open(os.path.join(folder, "Dockerfile"), "w").write(dockerfile)
    subprocess.run(["docker", "build", "-q", "-t", tag, folder], check=True, capture_output=True)

image("limits-site:1", "FROM caddy:2-alpine\nCOPY index.html /usr/share/caddy/index.html\n", {"index.html": "hi"})   # root, port 80
image("limits-node:1", 'FROM node:22-alpine\nUSER node\nCOPY server.js /app/server.js\nCMD ["node", "/app/server.js"]\n',
      {"server.js": "require('http').createServer((q,r)=>r.end('ok')).listen(3000)"})

started = []
site = run("limits-site:1", 80, {})
check("static site on port 80 still starts", site["ok"], True); started.append(site["container_id"])
a = run("limits-node:1", 3000, {}, network_name="api", project_network="vibe-project-901")
b = run("limits-node:1", 3000, {}, network_name="web", project_network="vibe-project-901")
other = run("limits-node:1", 3000, {}, network_name="spy", project_network="vibe-project-902")
for r in (a, b, other):
    check("node app starts", r["ok"], True); started.append(r["container_id"])

info = json.loads(subprocess.run(["docker", "inspect", a["container_id"]], capture_output=True, text=True).stdout)[0]["HostConfig"]
check("memory limit 512 MB", info["Memory"], 512 * 1024 * 1024)
check("1 CPU", info["NanoCpus"], 1_000_000_000)
check("process limit", info["PidsLimit"], 256)
check("no-new-privileges", info["SecurityOpt"], ["no-new-privileges"])
check("raw network packets removed", "CAP_NET_RAW" in (info["CapDrop"] or []), True)

def reach(container, host):
    probe = subprocess.run(["docker", "exec", container, "wget", "-q", "-T", "3", "-O", "-", f"http://{host}:3000"], capture_output=True, text=True)
    return probe.stdout.strip() == "ok"

check("same project: web reaches api", reach(b["container_id"], "api"), True)
check("other project can't reach api by name", reach(other["container_id"], "api"), False)
api_ip = json.loads(subprocess.run(["docker", "inspect", a["container_id"]], capture_output=True, text=True).stdout)[0]["NetworkSettings"]["Networks"]["vibe-project-901"]["IPAddress"]
check("other project can't reach api by address", reach(other["container_id"], api_ip), False)

os.environ["APP_LIMITS"] = "off"
free = run("limits-node:1", 3000, {}); started.append(free["container_id"])
info = json.loads(subprocess.run(["docker", "inspect", free["container_id"]], capture_output=True, text=True).stdout)[0]["HostConfig"]
check("APP_LIMITS=off: no memory limit", info["Memory"], 0)

for container_id in started:
    remove_container(container_id)
for name in ("vibe-project-901", "vibe-project-902"):
    subprocess.run(["docker", "network", "rm", name], capture_output=True)
print(f"\n{sum(results)}/{len(results)} passed")
