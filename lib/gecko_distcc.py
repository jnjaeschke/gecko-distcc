"""Configuration, worker probing and toolchain sync of gecko-distcc."""

import concurrent.futures
import fcntl
import os
import platform
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOME = Path.home()
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "gecko-distcc"
CONFIG_FILE = Path(os.environ.get("GECKO_DISTCC_CONFIG", CONFIG_HOME / "config"))
CACHE = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "gecko-distcc"
SSH = REPO / "bin/gecko-distcc-ssh"
# The DISTCC_HOSTS of the compiles, refreshed while they run.
HOSTS_FILE = CACHE / "hosts"
HOSTS_MAX_AGE = 60
TASKCLUSTER_ROOT_URL = "https://firefox-ci-tc.services.mozilla.com"

# The Taskcluster toolchain of the clang that runs on a worker platform.
TOOLCHAINS = {
    ("Darwin", "arm64"): "toolchain-macosx64-aarch64-clang",
    ("Darwin", "x86_64"): "toolchain-macosx64-clang",
    ("Linux", "aarch64"): "toolchain-linux64-aarch64-clang",
    ("Linux", "x86_64"): "toolchain-linux64-clang",
}

DEFAULTS = {
    # Workers as `host[/jobs]`, `host` as ssh takes it. Without jobs, a worker
    # gets as many as it has CPUs.
    "GECKO_DISTCC_WORKERS": "",
    # Options for every ssh connection to a worker. Settings of a single host
    # belong in ~/.ssh/config.
    "GECKO_DISTCC_SSH_OPTIONS": "",
    # Where a worker keeps its clang and distccd wrapper, relative to its $HOME.
    "GECKO_DISTCC_REMOTE_ROOT": ".local/opt/gecko-distcc",
    # Compile jobs on this machine; empty for its CPU count.
    "GECKO_DISTCC_LOCAL_JOBS": "",
    # Upper bound of the jobs of a build; empty for none.
    "GECKO_DISTCC_MAX_JOBS": "",
    # Preprocessing jobs on this machine, see --localslots_cpp in distcc(1).
    "GECKO_DISTCC_LOCALSLOTS_CPP": "16",
    # Seconds to wait for a worker when the mozconfig is read.
    "GECKO_DISTCC_PROBE_TIMEOUT": "3",
    # buildcache binary; empty for the one in PATH. Without one, compiles
    # aren't cached.
    "GECKO_DISTCC_BUILDCACHE": "",
}


def load_config():
    """Reads the config file, lets the environment override it, and exports
    the result so that the scripts started from here see it."""
    values = dict(DEFAULTS)
    if CONFIG_FILE.is_file():
        for line in CONFIG_FILE.read_text().splitlines():
            words = shlex.split(line, comments=True)
            if words and "=" in words[0]:
                key, value = words[0].split("=", 1)
                values[key] = os.path.expanduser(os.path.expandvars(value))
    for key in values:
        if key in os.environ:
            values[key] = os.environ[key]
        os.environ[key] = values[key]
    return values


def mozbuild():
    return Path(os.environ.get("MOZBUILD_STATE_PATH", HOME / ".mozbuild"))


def local_clang():
    return mozbuild() / "clang/bin/clang"


def local_platform():
    return platform.system(), platform.machine()


def clang_version(clang):
    output = subprocess.check_output([str(clang), "--version"], text=True)
    return output.splitlines()[0], subprocess.check_output(
        [str(clang), "-dumpversion"], text=True
    ).strip()


def ssh(host, script, *args, timeout, stdin=subprocess.DEVNULL):
    """Runs the sh script on host with args, and returns its output."""
    command = shlex.join(["sh", "-c", "set -eu\n" + script, "sh", *args])
    return subprocess.run(
        [str(SSH), host, command],
        stdin=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    ).stdout


FIND_DISTCCD = """
find_distccd() {
    for candidate in "$root/bin/distccd" "$(command -v distccd || true)" \\
            /opt/homebrew/opt/distcc/bin/distccd /usr/local/opt/distcc/bin/distccd \\
            /usr/bin/distccd /usr/local/bin/distccd; do
        if test -n "$candidate" && test -x "$candidate"; then
            printf '%s\\n' "$candidate"
            return
        fi
    done
}
"""

PROBE = FIND_DISTCCD + """
root="$HOME/$1"
printf '%s\\n' "$root" "$(uname -s)" "$(uname -m)"
getconf _NPROCESSORS_ONLN 2>/dev/null || sysctl -n hw.ncpu
if test -r /proc/meminfo; then
    echo $(( $(grep '^MemTotal:' /proc/meminfo | tr -dc 0-9) * 1024 ))
else
    sysctl -n hw.memsize
fi
printf 'distccd=%s\\n' "$(find_distccd)"
if test -x "$root/clang/bin/clang"; then
    "$root/clang/bin/clang" --version | head -n 1
    "$root/clang/bin/clang" -dumpversion
fi
if test -x "$root/worker"; then echo worker; fi
"""


@dataclass
class Worker:
    host: str
    jobs: int | None = None
    root: str = ""
    platform: tuple = ()
    cpus: int = 0
    memory: int = 0
    distccd: str = ""
    version_line: str = ""
    version: str = ""
    has_worker: bool = False
    error: str = ""

    @property
    def reachable(self):
        return not self.error

    def clang_matches(self, local_line, local_version):
        # The same build of clang on the same platform, else the same version.
        if self.platform == local_platform():
            return self.version_line == local_line
        return bool(self.version) and self.version == local_version

    def ready(self, local_line, local_version):
        return self.reachable and self.has_worker and self.clang_matches(
            local_line, local_version
        )

    def distcc_host(self):
        # distcc connects with ssh to `@host` and to `user@host`.
        host = self.host if "@" in self.host else "@" + self.host
        return f"{host}/{self.jobs or self.cpus}:{self.root}/worker,lzo"


def save_workers(specs):
    """Sets GECKO_DISTCC_WORKERS in the config file to specs."""
    line = "GECKO_DISTCC_WORKERS=" + shlex.quote(" ".join(specs))
    lines = CONFIG_FILE.read_text().splitlines() if CONFIG_FILE.is_file() else []
    for index, existing in enumerate(lines):
        if existing.lstrip().startswith("GECKO_DISTCC_WORKERS="):
            lines[index] = line
            break
    else:
        lines.append(line)
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text("\n".join(lines) + "\n")


def configured_workers(config):
    workers = []
    for spec in config["GECKO_DISTCC_WORKERS"].split():
        host, _, jobs = spec.partition("/")
        workers.append(Worker(host, int(jobs) if jobs else None))
    return workers


def probe(worker, config, timeout):
    try:
        lines = ssh(
            worker.host, PROBE, config["GECKO_DISTCC_REMOTE_ROOT"], timeout=timeout
        ).splitlines()
        worker.root, system, machine, cpus, memory, distccd = lines[:6]
        worker.platform = (system, machine)
        worker.cpus = int(cpus)
        worker.memory = int(memory)
        worker.distccd = distccd.removeprefix("distccd=")
        rest = lines[6:]
        worker.has_worker = rest[-1:] == ["worker"]
        if worker.has_worker:
            rest = rest[:-1]
        if len(rest) == 2:
            worker.version_line, worker.version = rest
    except subprocess.CalledProcessError as error:
        lines = (error.stderr or "").strip().splitlines()
        worker.error = lines[-1] if lines else f"exit status {error.returncode}"
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        worker.error = str(error).splitlines()[0] if str(error) else type(error).__name__
    return worker


def probe_all(workers, config, timeout):
    if not workers:
        return []
    with concurrent.futures.ThreadPoolExecutor(len(workers)) as pool:
        return list(pool.map(lambda w: probe(w, config, timeout), workers))


def local_jobs(config):
    return int(config["GECKO_DISTCC_LOCAL_JOBS"] or os.cpu_count())


def build_jobs(config):
    """The jobs of a build: the local ones, and those of every worker, whether
    it's reachable or not. A job without a free distcc slot waits for one."""
    jobs = local_jobs(config) + sum(w.jobs or 0 for w in configured_workers(config))
    if config["GECKO_DISTCC_MAX_JOBS"]:
        jobs = min(jobs, int(config["GECKO_DISTCC_MAX_JOBS"]))
    return jobs


def refresh_hosts(config, topsrcdir, wait):
    """Probes the workers and writes the DISTCC_HOSTS of the compiles to
    HOSTS_FILE. With wait, waits for a refresh that already runs, and skips
    probing if that left a fresh file; otherwise leaves that refresh alone."""
    CACHE.mkdir(parents=True, exist_ok=True)
    with (CACHE / "hosts.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            return
        if wait and HOSTS_FILE.is_file() and (
                time.time() - HOSTS_FILE.stat().st_mtime < HOSTS_MAX_AGE):
            return
        hosts = ""
        if shutil.which("distcc"):
            local_line, local_version = clang_version(local_clang())
            workers = probe_all(configured_workers(config), config,
                                float(config["GECKO_DISTCC_PROBE_TIMEOUT"]))
            ready = [w for w in workers if w.ready(local_line, local_version)]
            spawn_sync([w.host for w in workers
                        if w.reachable and w.distccd and w not in ready], topsrcdir)
            # Local compiles go through distcc as well, so that concurrent
            # builds share its slots.
            hosts = " ".join(
                [w.distcc_host() for w in ready]
                + [f"localhost/{local_jobs(config)}",
                   f"--localslots_cpp={config['GECKO_DISTCC_LOCALSLOTS_CPP']}"]
            )
        temporary = HOSTS_FILE.with_suffix(".tmp")
        temporary.write_text(hosts + "\n")
        temporary.replace(HOSTS_FILE)


def spawn_sync(hosts, topsrcdir):
    """Starts syncing the toolchains of hosts in the background."""
    if hosts:
        subprocess.run(
            [str(REPO / "bin/gecko-distcc"), "sync", "--background",
             "--topsrcdir", str(topsrcdir), *hosts],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )


# Toolchain sync.

INSTALL = FIND_DISTCCD + """
root="$HOME/$1"
version=$2
mode=$3
worker_script=$4
mkdir -p "$root"
if test "$mode" = toolchain; then
    stage=$(mktemp -d "$root/.stage.XXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    gzip -dc | tar -xf - -C "$stage"
    actual=$("$stage/clang/bin/clang" -dumpversion)
    if test "$actual" != "$version"; then
        echo "Got clang $actual instead of $version" >&2
        exit 1
    fi
    rm -rf -- "$root/clang.old"
    if test -d "$root/clang"; then mv "$root/clang" "$root/clang.old"; fi
    mv "$stage/clang" "$root/clang"
    rm -rf -- "$root/clang.old"
fi
daemon=$(find_distccd)
if test -z "$daemon"; then
    echo "No distccd found" >&2
    exit 1
fi
printf '%s\\n' "$daemon" > "$root/distccd-path"
printf '%s\\n' "$root/clang/bin/clang" "$root/clang/bin/clang++" > "$root/allowed-compilers"
if test -f "$root/worker" && ! test -f "$root/worker.orig" &&
   ! grep -q gecko-distcc "$root/worker"; then
    cp -p "$root/worker" "$root/worker.orig"
fi
printf '%s' "$worker_script" > "$root/worker.new"
chmod 755 "$root/worker.new"
mv "$root/worker.new" "$root/worker"
"""


def log(message):
    print(message, flush=True)


def resolve_toolchain(topsrcdir, toolchain):
    """The task and artifact of the toolchain that the Gecko tree topsrcdir
    uses, as TASK_ID:ARTIFACT."""
    script = f"""
import os
from mozbuild.util import TASKCLUSTER_ROOT_URL, find_task_from_index
os.environ.setdefault("TASKCLUSTER_ROOT_URL", TASKCLUSTER_ROOT_URL)
from mozbuild.toolchains import toolchain_task_definitions
task = toolchain_task_definitions()[{toolchain!r}]
artifact = task["attributes"][task["kind"] + "-artifact"]
print("RESOLVED", find_task_from_index(task["optimization"]["index-search"]), artifact)
"""
    output = subprocess.run(
        ["./mach", "python", "-c", script],
        cwd=topsrcdir,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=600,
        check=True,
    ).stdout
    for line in output.splitlines():
        words = line.split()
        if words[:1] == ["RESOLVED"] and words[1] != "None":
            return words[1], words[2]
    raise RuntimeError(f"No {toolchain} task found for {topsrcdir}")


def download_toolchain(topsrcdir, toolchain):
    task_id, artifact = resolve_toolchain(topsrcdir, toolchain)
    directory = CACHE / "toolchains"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{toolchain}-{task_id}{''.join(Path(artifact).suffixes)}"
    if not path.is_file():
        url = f"{TASKCLUSTER_ROOT_URL}/api/queue/v1/task/{task_id}/artifacts/{artifact}"
        log(f"Downloading {url}")
        partial = path.with_name(path.name + ".part")
        subprocess.run(
            ["curl", "-fsSL", "--retry", "3", "-o", str(partial), url],
            check=True,
            timeout=1800,
        )
        partial.replace(path)
        for old in directory.glob(f"{toolchain}-*"):
            if old != path:
                old.unlink()
    return path


def install(worker, config, version, toolchain_stream):
    """Installs the worker script on worker, and the clang streamed by the
    command toolchain_stream as a tar of a clang/ directory, if any."""
    args = [
        config["GECKO_DISTCC_REMOTE_ROOT"],
        version,
        "toolchain" if toolchain_stream else "worker-only",
        (REPO / "remote/worker").read_text(),
    ]
    if not toolchain_stream:
        ssh(worker.host, INSTALL, *args, timeout=120)
        return
    producer = subprocess.Popen(toolchain_stream, stdout=subprocess.PIPE)
    gzip = subprocess.Popen(
        ["gzip", "-1"], stdin=producer.stdout, stdout=subprocess.PIPE
    )
    producer.stdout.close()
    try:
        ssh(worker.host, INSTALL, *args, timeout=3600, stdin=gzip.stdout)
    finally:
        gzip.stdout.close()
        gzip.wait()
        producer.wait()
    if producer.returncode or gzip.returncode:
        raise RuntimeError(f"{toolchain_stream[0]} failed")


def sync(worker, config, topsrcdir):
    CACHE.joinpath("sync").mkdir(parents=True, exist_ok=True)
    with (CACHE / "sync" / f"{worker.host}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log(f"{worker.host}: a sync is already running")
            return
        local_line, local_version = clang_version(local_clang())
        probe(worker, config, timeout=15)
        if not worker.reachable:
            log(f"{worker.host}: unreachable: {worker.error}")
            return
        if worker.ready(local_line, local_version):
            log(f"{worker.host}: up to date with clang {local_version}")
            return
        if worker.clang_matches(local_line, local_version):
            log(f"{worker.host}: installing the worker")
            install(worker, config, local_version, None)
        elif worker.platform == local_platform():
            log(f"{worker.host}: installing clang {local_version} from {mozbuild()}")
            install(worker, config, local_version,
                    ["tar", "-C", str(mozbuild()), "-cf", "-", "clang"])
        else:
            toolchain = TOOLCHAINS.get(worker.platform)
            if not toolchain:
                raise RuntimeError(f"No clang toolchain for {worker.platform}")
            path = download_toolchain(topsrcdir, toolchain)
            log(f"{worker.host}: installing clang {local_version} from {path.name}")
            install(worker, config, local_version, ["zstd", "-dc", str(path)])
        probe(worker, config, timeout=15)
        if not worker.ready(local_line, local_version):
            raise RuntimeError(f"clang on {worker.host} is {worker.version_line!r}")
        log(f"{worker.host}: installed clang {worker.version}")


def find_buildcache(config):
    configured = config["GECKO_DISTCC_BUILDCACHE"]
    return configured or shutil.which("buildcache") or ""
