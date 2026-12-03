"""Configuration, worker probing and toolchain sync of gecko-distcc."""

import concurrent.futures
import fcntl
import hashlib
import json
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HOME = Path.home()
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config")) / "gecko-distcc"
CONFIG_FILE = Path(os.environ.get("GECKO_DISTCC_CONFIG", CONFIG_HOME / "config"))
CACHE = Path(os.environ.get("XDG_CACHE_HOME", HOME / ".cache")) / "gecko-distcc"
SSH = REPO / "bin/gecko-distcc-ssh"
HOSTS_MAX_AGE = 60
# Local clangs that no build used for this long are removed.
LOCAL_CLANG_MAX_AGE = 30 * 24 * 3600
# The paths of a Gecko tree that its clang toolchain task depends on.
TREE_CLANG_INPUTS = (
    "taskcluster",
    "build/build-clang",
    "python/sites",
)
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
    # Where a worker keeps its clangs and distccd wrapper, relative to its $HOME.
    "GECKO_DISTCC_REMOTE_ROOT": ".local/opt/gecko-distcc",
    # The clangs a worker keeps: those of the most recently synced trees.
    "GECKO_DISTCC_REMOTE_CLANGS": "3",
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


def local_platform():
    return platform.system(), platform.machine()


def log(message):
    print(message, flush=True)


@dataclass
class Clang:
    """A build of the clang toolchain of the local platform, as a Gecko tree
    pins it. Its id names its directory here and on the workers."""

    id: str
    route: str = ""

    @property
    def root(self):
        return mozbuild() / "clang-versions" / self.id

    @property
    def bin(self):
        return self.root / "clang/bin"

    @property
    def compiler(self):
        return self.bin / "clang"

    @property
    def digest(self):
        return self.route.rsplit(".", 1)[-1]


def build_clang():
    """The clang of the build that runs this, as the mozconfig exported it."""
    clang_id = os.environ.get("GECKO_DISTCC_CLANG_ID")
    return Clang(clang_id) if clang_id else None


def lookup_running():
    """Whether this runs in the mach of mach_python, which mustn't start
    another one: the mozconfig runs gecko-distcc, which runs mach_python."""
    return bool(os.environ.get("GECKO_DISTCC_LOOKUP"))


def mach_python(topsrcdir, script, timeout):
    """Runs script with `mach python` in topsrcdir, and returns the words of
    its output line that starts with RESULT. That mach reads an empty
    mozconfig, so that it can't run gecko-distcc."""
    if lookup_running():
        raise RuntimeError("gecko-distcc runs in its own `mach python`")
    CACHE.mkdir(parents=True, exist_ok=True)
    empty = CACHE / "empty-mozconfig"
    empty.write_text("")
    env = dict(os.environ, MOZCONFIG=str(empty), GECKO_DISTCC_LOOKUP="1",
               GECKO_DISTCC_IN_MOZCONFIG="1")
    output = subprocess.run(
        ["./mach", "python", "-c", script],
        cwd=topsrcdir,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    ).stdout
    for line in output.splitlines():
        words = line.split()
        if words[:1] == ["RESULT"]:
            return words[1:]
    raise RuntimeError(f"No result from `mach python` in {topsrcdir}")


def tree_key(topsrcdir):
    """A key of the inputs of the clang toolchain task of the git checkout
    topsrcdir, or None if that isn't a git checkout."""
    try:
        trees = subprocess.run(
            ["git", "ls-tree", "HEAD", "--", *TREE_CLANG_INPUTS],
            cwd=topsrcdir, capture_output=True, text=True, check=True,
        ).stdout
        changes = subprocess.run(
            ["git", "diff", "HEAD", "--", *TREE_CLANG_INPUTS],
            cwd=topsrcdir, capture_output=True, text=True, check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    toolchain = TOOLCHAINS[local_platform()]
    return hashlib.sha256(f"{toolchain}\n{trees}\n{changes}".encode()).hexdigest()


def tree_clang(topsrcdir):
    """The clang that the Gecko tree topsrcdir builds with on this platform."""
    key = tree_key(topsrcdir)
    cache = CACHE / "trees" / f"{key}.json" if key else None
    if cache and cache.is_file():
        route = json.loads(cache.read_text())["route"]
    else:
        toolchain = TOOLCHAINS[local_platform()]
        (route,) = mach_python(topsrcdir, f"""
from mozbuild.toolchains import toolchain_task_definitions
task = toolchain_task_definitions()[{toolchain!r}]
print("RESULT", task["optimization"]["index-search"][0])
""", timeout=600)
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache.with_suffix(".tmp")
            temporary.write_text(json.dumps({"route": route}))
            temporary.replace(cache)
    # gecko.cache.level-3.toolchains.v3.linux64-clang-23.hash.DIGEST
    words = route.split(".")
    return Clang(f"{words[-3]}-{words[-1][:16]}", route)


def install_local_clang(clang, topsrcdir):
    """Installs clang in its directory unless it's there, from the clang that
    mach bootstrapped if that is the same, else from Taskcluster."""
    marker = clang.root / ".used"
    if clang.compiler.exists():
        marker.touch()
        return
    versions = clang.root.parent
    versions.mkdir(parents=True, exist_ok=True)
    with (versions / f".{clang.id}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if clang.compiler.exists():
            return
        stage = Path(tempfile.mkdtemp(dir=versions, prefix=".stage-"))
        try:
            bootstrapped = mozbuild() / "clang"
            index = mozbuild() / "indices/clang"
            if (index.is_file() and index.read_text().strip() == clang.digest
                    and (bootstrapped / "bin/clang").exists()):
                print(f"gecko-distcc: linking {clang.root} to {bootstrapped}",
                      file=sys.stderr)
                subprocess.run(["cp", "-al", str(bootstrapped), str(stage / "clang")],
                               check=True)
            else:
                path = download_toolchain(topsrcdir, TOOLCHAINS[local_platform()])
                print(f"gecko-distcc: installing {clang.root} from {path.name}",
                      file=sys.stderr)
                with subprocess.Popen(["zstd", "-dc", str(path)],
                                      stdout=subprocess.PIPE) as producer:
                    subprocess.run(["tar", "-xf", "-", "-C", str(stage)],
                                   stdin=producer.stdout, check=True)
                if producer.returncode:
                    raise RuntimeError(f"Can't decompress {path}")
            subprocess.run([str(stage / "clang/bin/clang"), "--version"],
                           stdout=subprocess.DEVNULL, check=True)
            (stage / ".used").touch()
            stage.rename(clang.root)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
    remove_unused_local_clangs(clang)


def remove_unused_local_clangs(current):
    now = time.time()
    for root in current.root.parent.iterdir():
        if root == current.root or root.name.startswith("."):
            continue
        marker = root / ".used"
        try:
            unused = now - marker.stat().st_mtime > LOCAL_CLANG_MAX_AGE
        except FileNotFoundError:
            unused = True
        if unused:
            shutil.rmtree(root, ignore_errors=True)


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
for dir in "$root"/clangs/*; do
    if test -x "$dir/clang/bin/clang"; then
        printf 'clang %s %s %s\\n' "${dir##*/}" "$("$dir/clang/bin/clang" -dumpversion)" \\
            "$("$dir/clang/bin/clang" --version | head -n 1)"
    fi
done
if test -x "$root/worker" && grep -q DISTCC_CMDLIST_NUMWORDS "$root/worker"; then
    echo worker
fi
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
    # The installed clangs, as {id: (version, version line)}.
    clangs: dict = field(default_factory=dict)
    has_worker: bool = False
    error: str = ""

    @property
    def reachable(self):
        return not self.error

    def clang_matches(self, clang, local_line, local_version):
        # The same build of clang on the same platform, else the same version.
        version, version_line = self.clangs.get(clang.id, ("", ""))
        if self.platform == local_platform():
            return version_line == local_line
        return bool(version) and version == local_version

    def ready(self, clang, local_line, local_version):
        return self.reachable and self.has_worker and self.clang_matches(
            clang, local_line, local_version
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
        worker.clangs = {}
        for line in lines[6:]:
            if line == "worker":
                worker.has_worker = True
            elif line.startswith("clang "):
                _, clang_id, version, version_line = line.split(" ", 3)
                worker.clangs[clang_id] = (version, version_line)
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


def hosts_file(clang):
    """The DISTCC_HOSTS of the compiles with clang, refreshed while they run."""
    return CACHE / f"hosts-{clang.id}"


def refresh_hosts(config, topsrcdir, clang, wait):
    """Probes the workers and writes the DISTCC_HOSTS of the compiles with clang
    to its hosts_file. With wait, waits for a refresh that already runs, and
    skips probing if that left a fresh file; otherwise leaves that refresh
    alone."""
    CACHE.mkdir(parents=True, exist_ok=True)
    path = hosts_file(clang)
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            return
        if wait and path.is_file() and (
                time.time() - path.stat().st_mtime < HOSTS_MAX_AGE):
            return
        hosts = ""
        if shutil.which("distcc"):
            local_line, local_version = clang_version(clang.compiler)
            workers = probe_all(configured_workers(config), config,
                                float(config["GECKO_DISTCC_PROBE_TIMEOUT"]))
            ready = [w for w in workers if w.ready(clang, local_line, local_version)]
            spawn_sync([w.host for w in workers
                        if w.reachable and w.distccd and w not in ready], topsrcdir)
            # Local compiles go through distcc as well, so that concurrent
            # builds share its slots.
            hosts = " ".join(
                [w.distcc_host() for w in ready]
                + [f"localhost/{local_jobs(config)}",
                   f"--localslots_cpp={config['GECKO_DISTCC_LOCALSLOTS_CPP']}"]
            )
        temporary = path.with_suffix(".tmp")
        temporary.write_text(hosts + "\n")
        temporary.replace(path)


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
clang_id=$5
keep=$6
dest="$root/clangs/$clang_id"
mkdir -p "$root/clangs"
if test "$mode" = toolchain; then
    stage=$(mktemp -d "$root/.stage.XXXXXX")
    trap 'rm -rf -- "$stage"' EXIT
    gzip -dc | tar -xf - -C "$stage"
    actual=$("$stage/clang/bin/clang" -dumpversion)
    if test "$actual" != "$version"; then
        echo "Got clang $actual instead of $version" >&2
        exit 1
    fi
    rm -rf -- "$dest.old"
    if test -d "$dest"; then mv "$dest" "$dest.old"; fi
    mv "$stage" "$dest"
    rm -rf -- "$dest.old"
fi
touch "$dest"
rm -rf -- "$root/clang" "$root/clang.old"
ls -t "$root/clangs" | tail -n "+$((keep + 1))" | while read -r old; do
    if test "$old" != "$clang_id"; then rm -rf -- "$root/clangs/$old"; fi
done
daemon=$(find_distccd)
if test -z "$daemon"; then
    echo "No distccd found" >&2
    exit 1
fi
printf '%s\\n' "$daemon" > "$root/distccd-path"
for dir in "$root"/clangs/*; do
    if test -d "$dir/clang/bin"; then
        printf '%s\\n' "$dir/clang/bin/clang" "$dir/clang/bin/clang++"
    fi
done > "$root/allowed-compilers.new"
mv "$root/allowed-compilers.new" "$root/allowed-compilers"
if test -f "$root/worker" && ! test -f "$root/worker.orig" &&
   ! grep -q gecko-distcc "$root/worker"; then
    cp -p "$root/worker" "$root/worker.orig"
fi
printf '%s' "$worker_script" > "$root/worker.new"
chmod 755 "$root/worker.new"
mv "$root/worker.new" "$root/worker"
"""


def resolve_toolchain(topsrcdir, toolchain):
    """The task and artifact of the toolchain that the Gecko tree topsrcdir
    uses, as TASK_ID:ARTIFACT."""
    task_id, artifact = mach_python(topsrcdir, f"""
import os
from mozbuild.util import TASKCLUSTER_ROOT_URL, find_task_from_index
os.environ.setdefault("TASKCLUSTER_ROOT_URL", TASKCLUSTER_ROOT_URL)
from mozbuild.toolchains import toolchain_task_definitions
task = toolchain_task_definitions()[{toolchain!r}]
artifact = task["attributes"][task["kind"] + "-artifact"]
print("RESULT", find_task_from_index(task["optimization"]["index-search"]), artifact)
""", timeout=600)
    if task_id == "None":
        raise RuntimeError(f"No {toolchain} task found for {topsrcdir}")
    return task_id, artifact


def download_toolchain(topsrcdir, toolchain):
    task_id, artifact = resolve_toolchain(topsrcdir, toolchain)
    directory = CACHE / "toolchains"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{toolchain}-{task_id}{''.join(Path(artifact).suffixes)}"
    if not path.is_file():
        url = f"{TASKCLUSTER_ROOT_URL}/api/queue/v1/task/{task_id}/artifacts/{artifact}"
        print(f"gecko-distcc: downloading {url}", file=sys.stderr, flush=True)
        partial = path.with_name(path.name + ".part")
        subprocess.run(
            ["curl", "-fsSL", "--retry", "3", "-o", str(partial), url],
            check=True,
            timeout=1800,
        )
        partial.replace(path)
    path.touch()
    for old in directory.glob(f"{toolchain}-*"):
        if time.time() - old.stat().st_mtime > LOCAL_CLANG_MAX_AGE:
            old.unlink()
    return path


def install(worker, config, clang, version, toolchain_stream):
    """Installs the worker script on worker, and the clang streamed by the
    command toolchain_stream as a tar of a clang/ directory as clang, if any."""
    args = [
        config["GECKO_DISTCC_REMOTE_ROOT"],
        version,
        "toolchain" if toolchain_stream else "worker-only",
        (REPO / "remote/worker").read_text(),
        clang.id,
        config["GECKO_DISTCC_REMOTE_CLANGS"],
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
        clang = tree_clang(topsrcdir)
        install_local_clang(clang, topsrcdir)
        local_line, local_version = clang_version(clang.compiler)
        probe(worker, config, timeout=15)
        if not worker.reachable:
            log(f"{worker.host}: unreachable: {worker.error}")
            return
        if worker.ready(clang, local_line, local_version):
            log(f"{worker.host}: up to date with {clang.id}")
            return
        if worker.clang_matches(clang, local_line, local_version):
            log(f"{worker.host}: installing the worker")
            install(worker, config, clang, local_version, None)
        elif worker.platform == local_platform():
            log(f"{worker.host}: installing {clang.id} from {clang.root}")
            install(worker, config, clang, local_version,
                    ["tar", "-C", str(clang.root), "-cf", "-", "clang"])
        else:
            toolchain = TOOLCHAINS.get(worker.platform)
            if not toolchain:
                raise RuntimeError(f"No clang toolchain for {worker.platform}")
            path = download_toolchain(topsrcdir, toolchain)
            log(f"{worker.host}: installing {clang.id} from {path.name}")
            install(worker, config, clang, local_version, ["zstd", "-dc", str(path)])
        probe(worker, config, timeout=15)
        if not worker.ready(clang, local_line, local_version):
            raise RuntimeError(
                f"{clang.id} on {worker.host} is {worker.clangs.get(clang.id)!r}")
        log(f"{worker.host}: installed {clang.id}, clang {local_version}")


def find_buildcache(config):
    configured = config["GECKO_DISTCC_BUILDCACHE"]
    return configured or shutil.which("buildcache") or ""
