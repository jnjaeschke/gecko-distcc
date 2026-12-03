# gecko-distcc

Distributes the C and C++ compiles of local Gecko builds with distcc over ssh to
other machines, including the compiles that load the Gecko clang plugin, and
keeps the clang of those machines equal to the local one.

A worker only gets compiles while its clang is the same as the local
`~/.mozbuild/clang`. When it isn't, its compiles run locally and the local clang
is installed on it in the background, for later builds.

## Setup

Here, the machine that builds:

- A Gecko checkout bootstrapped with `./mach bootstrap` (the clang in
  `~/.mozbuild/clang`).
- `distcc`, Python 3.10+, `curl`, and `zstd` if a worker has another platform.
- Optionally [buildcache](https://gitlab.com/bits-n-bites/buildcache), to cache
  the compiles.

```sh
./install.sh
```

links `bin/gecko-distcc` into `~/.local/bin` and `mozconfigs/gecko-distcc` into
`~/.mozconfigs`, and creates `~/.config/gecko-distcc/config` from
`config.example`. It installs none of the tools above.

A mozconfig enables distcc with one line, as its last line:

```sh
. "$HOME/.mozconfigs/gecko-distcc"
```

With buildcache, the snippet sets `--with-ccache`, which replaces a
`--with-ccache=buildcache` earlier in the mozconfig. A `--with-ccache` after the
snippet would win and leave distcc out.

On each worker, before it is added: gecko-distcc installs only the clang and its
own scripts there.

- ssh access without a password prompt. Settings of a single host (user, key,
  address family) belong in `~/.ssh/config`.
- distcc, from Homebrew on macOS or the distribution's package on Linux. Its
  daemon doesn't need to run: distcc starts it over ssh for each compile.
  gecko-distcc looks for `distccd` in `~/.local/opt/gecko-distcc/bin`, in the
  `PATH` of a non-interactive ssh session, and in the Homebrew and system
  prefixes.
- `bash`, `tar` and `gzip`, which macOS and most Linux distributions have.
- On macOS, the Command Line Tools (`make`, `xcrun`), to build the clang plugin
  there.

Then add the workers, in a Gecko checkout:

```sh
gecko-distcc add build-mac
gecko-distcc add user@build-linux/16
```

`add` checks that ssh reaches the machine and that it has distcc, shows its CPUs
and memory, adds it to `GECKO_DISTCC_WORKERS` in the config, and installs the
local clang on it. A worker gets one job per CPU unless the host is followed by
`/JOBS`; give fewer jobs to a machine that has other work to do.

`config.example` lists the other settings and their defaults. A variable of the
same name in the environment overrides the config file, and
`GECKO_DISTCC_CONFIG` names another config file.

## Platforms

- The machine that builds: Linux x86_64, with the Mozilla clang of
  `./mach bootstrap`. The scripts don't assume Linux, but a macOS build host is
  untested. Windows isn't supported.
- Workers: macOS arm64 is tested; the toolchain sync also knows Linux x86_64,
  Linux aarch64 and macOS x86_64. Workers compile for the target of the machine
  that builds.
- Compiles that load the clang plugin go to the workers of the same platform as
  the machine that builds, and to macOS workers, which build the plugin
  themselves. On other workers they run locally.

## Commands

- `gecko-distcc add HOST[/JOBS]`: adds a worker, see above.
- `gecko-distcc remove HOST`: removes a worker from the config. Its files stay in
  `~/.local/opt/gecko-distcc` on that machine.
- `gecko-distcc status`: the local clang, and per worker its platform, CPUs,
  memory, jobs, clang, and whether builds use it.
- `gecko-distcc sync [--background] [--topsrcdir DIR] [HOST...]`: installs the
  local clang and the distccd wrapper on the workers (all of them without
  HOST).
- `gecko-distcc mozconfig --topsrcdir DIR`: the mozconfig lines of a build in
  DIR. `mozconfigs/gecko-distcc` evaluates them.

## How it works

On a worker everything lives in `~/$GECKO_DISTCC_REMOTE_ROOT`
(`~/.local/opt/gecko-distcc`):

- `clang/`: the clang that compiles.
- `worker`: what distcc runs over ssh. It runs `distccd` (path in
  `distccd-path`) with `DISTCC_CMDLIST=allowed-compilers`, so that a compile
  for `clang` runs with `clang/bin/clang` of this directory.
- `plugins/<key>/`: the clang plugin builds, see below.

### The mozconfig and the workers

The output of `gecko-distcc mozconfig` depends only on the config, not on which
workers are up, because mach reconfigures whenever it changes. So reading the
mozconfig doesn't contact the workers, and a mozconfig that sources the snippet
costs nothing when no worker is reachable. `MOZ_PARALLEL_BUILD` is the local jobs
plus the jobs of all workers, at most `GECKO_DISTCC_MAX_JOBS`.

The compiles find their workers in `~/.cache/gecko-distcc/hosts`, the
`DISTCC_HOSTS` of the last probe. The first compile without it probes the
workers over ssh in parallel (`GECKO_DISTCC_PROBE_TIMEOUT` seconds); after a
minute, a compile starts a new probe in the background and goes on with the old
result. A worker is ready if it has the `worker` and a clang that matches the
local one: the same `clang --version` on the same platform, the same version
number on another one. A reachable worker that isn't ready is synced in the
background.

`DISTCC_HOSTS` always lists `localhost`, so local compiles go through distcc too.
distcc keeps its slots as lock files in `~/.cache/gecko-distcc/lock`, shared by
all builds: two concurrent builds share the local and remote compile slots
instead of running twice as many compiles. A make job that gets no slot waits
for one. Rust, linking and the other build steps aren't shared like that.

With buildcache, the build uses `bin/gecko-buildcache` as its ccache. It runs
buildcache with `BUILDCACHE_PREFIX=bin/gecko-distcc-prefix`, and the build also
caches Rust and the WebIDL codegen with it. Without buildcache, the build calls
`bin/gecko-distcc-prefix` as compiler wrapper.

### A compile

`bin/gecko-distcc-prefix` runs configure checks and everything but `-c` with the
compiler here. A compile with the Mozilla clang goes to `distcc clang
--target=<local target>`, so that a worker of any platform produces objects for
this one. A compile that loads the clang plugin goes to `bin/gecko-distcc-plugin`.

### The clang plugin

The plugin is a shared library built for the local clang, so a worker needs its
own build of it. For each plugin binary, keyed by its hash, `bin/gecko-distcc-plugin`
sends the plugin sources and `remote/plugin/` to the workers, where
`remote/plugin/deploy`:

- on the local platform, installs the local plugin,
- on macOS, builds the plugin against the worker's clang with
  `remote/plugin/Makefile` and the defines of the local plugin build,
- elsewhere, fails, so that the plugin compiles stay off that worker.

It installs a `worker` that only allows the `compiler` wrapper of that
deployment, which swaps the plugin path in the arguments for the one built
there. The deployed workers are recorded for 10 minutes in
`~/.cache/gecko-distcc/plugin/<key>/`. If no worker could deploy the plugin,
the compile runs locally.

Mozilla's macOS clang ships its static LLVM libraries as LTO bitcode that the
Apple linker can't read, so the plugin is linked with `-fuse-ld=lld`.

### Toolchain sync

`gecko-distcc sync` installs on a worker:

- of the local platform: `~/.mozbuild/clang` as it is,
- of another platform: the clang toolchain that the Gecko checkout
  (`--topsrcdir`, else `GECKO_DISTCC_TOPSRCDIR`, else the current directory)
  uses for that platform, resolved from the taskgraph with `./mach python` and
  downloaded from Taskcluster into `~/.cache/gecko-distcc/toolchains/`. Both
  clangs are built from the same LLVM source, so their versions match.

The clang is streamed over ssh, unpacked next to the old one, its version
checked, and then swapped in. A lock per host keeps syncs from overlapping.
Background syncs log to `~/.cache/gecko-distcc/sync/<host>.log`.

### buildcache

buildcache preprocesses and hashes each compile here, and runs a miss through
`BUILDCACHE_PREFIX`, which hands it to distcc. A compile that loads the clang
plugin names the plugin only by its path, so `bin/gecko-buildcache` adds the
plugin binary to its hash with `BUILDCACHE_HASH_EXTRA_FILES`.

The rest is buildcache's own behavior: it hashes the preprocessed source without
line markers and without `-I` and `-D` paths, so worktrees share cache entries.
An object with debug information then names the source paths of the worktree
that compiled it. To keep the paths of each worktree, set
`BUILDCACHE_ACCURACY=STRICT` in the mozconfig. Rust compiles aren't
distributed.

## Troubleshooting

- Which workers a build uses: `gecko-distcc status`, or `./mach environment`
  and look at `DISTCC_HOSTS`.
- A worker is unreachable: `bin/gecko-distcc-ssh <host> true`.
- Plugin compiles run locally: `~/.cache/gecko-distcc/plugin/<key>/deploy-errors.log`.
  A record of `[]` keeps the compiles off the workers for 10 minutes; delete it
  to retry.
- Toolchain sync: `~/.cache/gecko-distcc/sync/<host>.log`, or
  `gecko-distcc sync <host>` in a Gecko checkout.
- Running distcc jobs: `DISTCC_DIR=~/.cache/gecko-distcc distccmon-text 1`.
