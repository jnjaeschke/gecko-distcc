# gecko-distcc

Distributes the C and C++ compiles of local Gecko builds with distcc over ssh to
other machines, including the compiles that load the Gecko clang plugin.

Every checkout builds with the clang it pins, so worktrees on different
revisions build side by side with different clangs. The workers keep the clangs
of the recently synced checkouts, and a compile runs with the clang of its
build. A worker that lacks that clang gets none of the compiles of the build:
they run locally, and the clang is installed on the worker in the background,
for later builds.

## Setup

Here, the machine that builds:

- A Gecko checkout bootstrapped with `./mach bootstrap`.
- `distcc`, Python 3.10+, `curl` and `zstd`.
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

The snippet also sets the compilers to the clang of the checkout, with
`--enable-bootstrap=-clang`, `CC`, `CXX`, `HOST_CC` and `HOST_CXX`. An objdir that
was configured before keeps the clang that `./mach bootstrap` shares between
all checkouts until mach reconfigures it, which the changed mozconfig triggers.
Reading the mozconfig warns about an objdir that still uses it.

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
clang of the checkout on it. A worker gets one job per CPU unless the host is followed by
`/JOBS`; give fewer jobs to a machine that has other work to do.

`config.example` lists the other settings and their defaults. A variable of the
same name in the environment overrides the config file, and
`GECKO_DISTCC_CONFIG` names another config file.

## Platforms

- The machine that builds: Linux x86_64, with the Mozilla clang that the
  checkout pins. The scripts don't assume Linux, but a macOS build host is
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
  `~/$GECKO_DISTCC_REMOTE_ROOT` on that machine.
- `gecko-distcc status [--topsrcdir DIR]`: the clang of the checkout, and per
  worker its platform, CPUs, memory, jobs, clangs, and whether builds of the
  checkout use it.
- `gecko-distcc sync [--background] [--topsrcdir DIR] [HOST...]`: installs the
  clang of the checkout and the distccd wrapper on the workers (all of them
  without HOST).
- `gecko-distcc mozconfig --topsrcdir DIR`: the mozconfig lines of a build in
  DIR. `mozconfigs/gecko-distcc` evaluates them.

## How it works

On a worker everything lives in `~/$GECKO_DISTCC_REMOTE_ROOT`
(`~/.local/opt/gecko-distcc`):

- `clangs/<ID>/clang/`: the clangs that compile, by the ID of the clang of the
  checkout (see below).
- `worker`: what distcc runs over ssh. It runs `distccd` (path in
  `distccd-path`) with `DISTCC_CMDLIST=allowed-compilers` and
  `DISTCC_CMDLIST_NUMWORDS=4`. A compile names its compiler as
  `~/.mozbuild/clang-versions/<ID>/clang/bin/clang++`, and distccd runs the
  entry of `allowed-compilers` with the same last four path components:
  `clangs/<ID>/clang/bin/clang++` of this directory.
- `plugins/<key>/`: the clang plugin builds, see below.

### The clang of a checkout

The ID of the clang of a checkout names the Taskcluster toolchain and the hash
of its inputs, as in `linux64-clang-23-c6d98d5611948b14`. `gecko-distcc
mozconfig` looks it up in the taskgraph with `./mach python`, which takes a few
seconds, and caches it in `~/.cache/gecko-distcc/trees/` by the git trees of
`taskcluster`, `build/build-clang` and `python/sites` and their uncommitted
changes. Later reads of the mozconfig take a fraction of a second.

That `./mach python` reads an empty mozconfig, and the snippet and the lookup
check `GECKO_DISTCC_IN_MOZCONFIG` and `GECKO_DISTCC_LOOKUP`: reading the
mozconfig must never run mach that reads it again.

The clang lives in `~/.mozbuild/clang-versions/<ID>/clang`. If the clang that
`./mach bootstrap` installed in `~/.mozbuild/clang` is the same one, it is
hard-linked from there; otherwise it is downloaded from Taskcluster into
`~/.cache/gecko-distcc/toolchains/`. Each read of the mozconfig marks the clang
as used, and an installation removes the clangs that no build used for 30 days.

### The mozconfig and the workers

The output of `gecko-distcc mozconfig` depends only on the config, not on which
workers are up, because mach reconfigures whenever it changes. So reading the
mozconfig doesn't contact the workers, and a mozconfig that sources the snippet
costs nothing when no worker is reachable. `MOZ_PARALLEL_BUILD` is the local jobs
plus the jobs of all workers, at most `GECKO_DISTCC_MAX_JOBS`.

The compiles find their workers in `~/.cache/gecko-distcc/hosts-<ID>`, the
`DISTCC_HOSTS` of the last probe for the clang of the build. The first compile
without it probes the workers over ssh in parallel
(`GECKO_DISTCC_PROBE_TIMEOUT` seconds); after a minute, a compile starts a new
probe in the background and goes on with the old result. A worker is ready if
it has the `worker` and a clang of the same ID that matches the local one: the
same `clang --version` on the same platform, the same version number on another
one. A reachable worker that isn't ready is synced in the background.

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
compiler here. A compile with the clang of the build goes to `distcc clang
--target=<local target>`, so that a worker of any platform produces objects for
this one. A compile that loads the clang plugin goes to `bin/gecko-distcc-plugin`.

### The clang plugin

The plugin is a shared library built for the clang of the build, so a worker
needs its own build of it. For each plugin binary and clang, keyed by the hash
of both, `bin/gecko-distcc-plugin`
sends the plugin sources and `remote/plugin/` to the workers, where
`remote/plugin/deploy`:

- on the local platform, installs the local plugin,
- on macOS, builds the plugin against the worker's clang of that ID with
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

`gecko-distcc sync` installs the clang of the Gecko checkout (`--topsrcdir`,
else `GECKO_DISTCC_TOPSRCDIR`, else the current directory) in `clangs/<ID>` of
a worker:

- of the local platform: `~/.mozbuild/clang-versions/<ID>/clang` as it is,
- of another platform: the clang toolchain that the checkout uses for that
  platform, resolved from the taskgraph with `./mach python` and downloaded
  from Taskcluster into `~/.cache/gecko-distcc/toolchains/`. Both clangs are
  built from the same LLVM source, so their versions match.

The clang is streamed over ssh, unpacked next to the others, its version
checked, and then moved into place. A worker keeps the clangs of the
`GECKO_DISTCC_REMOTE_CLANGS` most recently synced checkouts and removes older
ones. A lock per host keeps syncs from overlapping. Background syncs log to
`~/.cache/gecko-distcc/sync/<host>.log`.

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

- Which workers a build uses: `gecko-distcc status` in its checkout.
- An objdir still builds with `~/.mozbuild/clang`: reading the mozconfig warns
  about it. `./mach configure` switches it to the clang of the checkout.
- A worker is unreachable: `bin/gecko-distcc-ssh <host> true`.
- Plugin compiles run locally: `~/.cache/gecko-distcc/plugin/<key>/deploy-errors.log`.
  A record of `[]` keeps the compiles off the workers for 10 minutes; delete it
  to retry.
- Toolchain sync: `~/.cache/gecko-distcc/sync/<host>.log`, or
  `gecko-distcc sync <host>` in a Gecko checkout.
- Running distcc jobs: `DISTCC_DIR=~/.cache/gecko-distcc distccmon-text 1`.
