
import http.client
import subprocess
import tempfile
import zipfile
import time
import threading
import os
from vibe_agent.manifest import Manifest
from vibe_agent.inspector.inspector import is_never_needed


# --------------build----------------------------------------------------------

def unpack_upload( path: str ) -> str:
    temporary_folder = tempfile.mkdtemp(prefix="vibe-build-")
    with zipfile.ZipFile(path)as zip_file:
        # skip node_modules, .git and the like: the build never uses them
        names = [name for name in zip_file.namelist() if not is_never_needed(name)]
        zip_file.extractall(temporary_folder, members=names)
    return temporary_folder

def find_build_folder( temporary_folder:  str, manifest: Manifest ) -> str:
    if manifest.workspace_root is not None:
        return temporary_folder+ "/" + manifest.workspace_root
    return temporary_folder + "/" + manifest.folder



def write_build_files( build_folder: str, dockerfile: str,dockerignore:str) -> None:
    with open(os.path.join(build_folder, "Dockerfile"),'w') as file:
        file.write(dockerfile) 
    with open(os.path.join(build_folder, ".dockerignore"), 'w') as file:
        file.write(dockerignore) 


# NEW (security): limits for the BUILD step, so a hostile uploaded project can't exhaust the host while its image
# is being built (the deployed container already gets limit_flags()). Change these in vibe-agent/.env;
# BUILD_LIMITS=off turns them off if a legitimate build genuinely needs more. Note: this BuildKit honors --memory
# and --ulimit but NOT --cpu-* , so a build-time CPU cap and egress filtering for the build network are set on the
# server (buildkitd / firewall), not here.
BUILD_MEMORY = os.environ.get("BUILD_MEMORY", "2g")      # builds (webpack/vite/next) need more than the runtime
BUILD_PROCS = os.environ.get("BUILD_PROCS", "1024")      # caps process forks during the build (stops fork bombs)
BUILD_FILES = os.environ.get("BUILD_FILES", "4096")      # caps open file descriptors during the build


def build_limit_flags() -> list[str]:
    if os.environ.get("BUILD_LIMITS", "on").lower() == "off":
        return []
    return ["--memory", BUILD_MEMORY, "--memory-swap", BUILD_MEMORY,
            "--ulimit", "nproc=" + BUILD_PROCS + ":" + BUILD_PROCS,
            "--ulimit", "nofile=" + BUILD_FILES + ":" + BUILD_FILES]


def build_image(build_folder: str, tag: str, build_args: dict[str, str], timeout_seconds: int, on_line=None ) -> dict:
    command = ["docker", "build", "--progress=plain"] + build_limit_flags() + ["-t", tag] + build_arg_flags(build_args) + ["."]
    if on_line is not None:
        return build_image_streaming(command, build_folder, timeout_seconds, on_line)
    

    try:
        result = subprocess.run(command,capture_output=True, text=True,cwd=build_folder, timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        return {"ok": False, "logs": "Build took longer than " + str(timeout_seconds) + " seconds"}
    
    logs  = result.stdout + result.stderr

    if result.returncode != 0:
        return {"ok": False, "logs": logs}
    return {"ok":True, "logs":logs}


def build_image_streaming(command: list[str], build_folder: str, timeout_seconds: int, on_line) -> dict:
    # same as build_image, but hands each output line to on_line as docker prints it (live progress)
    process = subprocess.Popen(command, cwd=build_folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    timed_out = threading.Event()

    def stop():
        timed_out.set()
        process.kill()

    timer = threading.Timer(timeout_seconds, stop)
    timer.start()
    lines = []
    try:
        for line in process.stdout:
            line = line.rstrip("\n")
            lines.append(line)
            on_line(line)
        process.wait()
    finally:
        timer.cancel()

    logs = "\n".join(lines)
    if timed_out.is_set():
        return {"ok": False, "logs": logs + "\nBuild took longer than " + str(timeout_seconds) + " seconds"}
    if process.returncode != 0:
        return {"ok": False, "logs": logs}
    return {"ok": True, "logs": logs}


BUILD_TIMEOUT_SECONDS = 600
def build(unpacked: str, manifest: Manifest, dockerfile: str, dockerignore:str, tag: str ,build_args: dict[str, str], timeout_seconds: int = BUILD_TIMEOUT_SECONDS, on_line=None ) -> dict:
    
    build_folder = find_build_folder(unpacked,manifest)
    write_build_files(build_folder,dockerfile, dockerignore)
    result = build_image(build_folder,tag,build_args,timeout_seconds, on_line)
    return result



#------------------run----------------------------------------------

def env_flags(runtime_env: dict[str,str]) -> list[str]:
    flags = []
    for key,value in runtime_env.items():
        flags.append("-e")
        flags.append(key+"="+value)
    return flags

def is_running(container_id: str) -> bool:
    result = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", container_id], capture_output=True, text=True)
    return result.stdout.strip() == "true"

def container_logs(container_id: str ) -> str:
    result = subprocess.run(["docker", "logs",container_id], capture_output=True, text=True)
    return result.stdout + result.stderr

 # run starts the container and Docker picks a free port on your machine for it. 
 # find_address asks Docker which one it picked, using docker port, which prints something like 127.0.0.1:32768. 
 # run puts http:// in front, and that's the app's URL
 
def find_address(container_id: str, port: int ) -> str:
    result = subprocess.run(["docker", "port", container_id, str(port)], capture_output=True, text=True)
    lines = result.stdout.splitlines()
    if not lines:
        return None
    return lines[0]

def remove_container( container_id: str ) -> None:
    subprocess.run(["docker", "rm", "-f", container_id], capture_output=True, text=True)


START_TIMEOUT_SECONDS = 120
# a path the app probably doesn't have. Not "/": a home page may need database tables,
# and those are only created after run() (the "database" stage)
READY_PATH = "/__vibe_ready"


def responds(address: str, timeout_seconds: float) -> bool:
    # any HTTP answer means the app is up, even a 404, a 500 or a redirect (http.client doesn't follow those).
    # an open port isn't enough: Docker accepts connections before the app is listening
    connection = http.client.HTTPConnection(address, timeout=timeout_seconds)
    try:
        connection.request("GET", READY_PATH)
        connection.getresponse()
        return True
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def finish_one_request(url: str) -> None:
    # asks for a page and reads ALL of it, so anything the app logs about it has been written
    connection = http.client.HTTPConnection(url.removeprefix("http://"), timeout=10)
    try:
        connection.request("GET", READY_PATH)
        connection.getresponse().read()
    except (OSError, http.client.HTTPException):
        pass                # only its log lines matter here
    finally:
        connection.close()
    time.sleep(1)           # docker needs a moment to collect the log


# connected apps share a network, so a frontend can reach its backend by name.
# CHANGED (security): one network per project, so one user's apps can never reach another user's apps.
# APPS_NETWORK is only the fallback when no project network is given (old callers)
APPS_NETWORK = "vibe-apps"


def make_apps_network(name: str = APPS_NETWORK) -> None:
    # fails harmlessly when it already exists. if it's really missing, docker run says so
    subprocess.run(["docker", "network", "create", name], capture_output=True, text=True)


# NEW (security): limits for every user app, so one app can't slow down or crash the others.
# Each can be changed in vibe-agent/.env; APP_LIMITS=off turns them all off
APP_MEMORY = os.environ.get("APP_MEMORY", "512m")        # most apps use about 150 MB
APP_CPUS = os.environ.get("APP_CPUS", "1")
APP_PIDS = os.environ.get("APP_PIDS", "256")            # stops runaway process forks
APP_LOG_SIZE = os.environ.get("APP_LOG_SIZE", "10m")    # logs can't fill the disk
# Linux powers web apps never need (raw network packets, device files, chroot...).
# The ones apps do use (binding port 80, switching user, owning files) are kept
DROPPED_POWERS = ["NET_RAW", "MKNOD", "SYS_CHROOT", "SETFCAP", "SETPCAP", "AUDIT_WRITE"]


def limit_flags() -> list[str]:
    if os.environ.get("APP_LIMITS", "on").lower() == "off":
        return []
    flags = ["--memory", APP_MEMORY, "--memory-swap", APP_MEMORY, "--cpus", APP_CPUS, "--pids-limit", APP_PIDS,
             "--security-opt", "no-new-privileges",
             "--log-opt", "max-size=" + APP_LOG_SIZE, "--log-opt", "max-file=3"]
    for power in DROPPED_POWERS:
        flags += ["--cap-drop", power]
    return flags


# starts the container and waits until the app answers.
# network_name: joins the apps network, where other apps can reach it by this name
# "timed_out": True means it kept running but never answered (so it didn't crash)
# CHANGED (security): project_network is that project's own network; the app joins it only when it is connected
def run ( tag:  str, port: int, runtime_env: dict[str, str], timeout_seconds: int = START_TIMEOUT_SECONDS, network_name: str | None = None,
          project_network: str | None = None ) -> dict:
    network_flags = []
    if network_name is not None:
        network = project_network or APPS_NETWORK
        make_apps_network(network)
        network_flags = ["--network", network, "--network-alias", network_name]
    command = (["docker", "run", "-d", "--pull", "never", "-p", "127.0.0.1::" + str(port)] + network_flags + limit_flags()
               + env_flags(runtime_env) + [tag])

    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        return {"ok": False, "logs": result.stderr}

    container_id = result.stdout.strip()
    deadline = time.monotonic() + timeout_seconds
    time.sleep(2)           # also catches apps that answer, then crash straight away

    if is_running(container_id) is False:
        logs = container_logs(container_id)
        remove_container(container_id)
        return {"ok":False,"logs":logs}

    address = find_address(container_id, port)
    if not address:
        remove_container(container_id)
        return {"ok": False, "logs": "The container is not listening on port " + str(port)}

    while True:
        # never wait past the deadline, and at most 10 seconds for one answer
        remaining = deadline - time.monotonic()
        if responds(address, max(1, min(10, remaining))):
            return{"ok": True, "container_id":container_id,"url":'http://' + address}

        if is_running(container_id) is False:
            logs = container_logs(container_id)
            remove_container(container_id)
            return {"ok": False, "logs": logs}

        if time.monotonic() >= deadline:
            logs = container_logs(container_id)
            remove_container(container_id)
            message = "The app did not answer on port " + str(port) + " within " + str(timeout_seconds) + " seconds"
            return {"ok": False, "timed_out": True, "logs": logs + "\n" + message}

        time.sleep(1)

def build_arg_flags( build_args: dict[str, str] ) -> list[str]:
    flags = []
    for key, value in build_args.items():
        flags.append('--build-arg')
        flags.append(key + '=' + value)
    return flags



