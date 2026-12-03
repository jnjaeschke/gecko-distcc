#!/bin/sh
# Links `gecko-distcc` into ~/.local/bin and the mozconfig snippet into
# ~/.mozconfigs, and creates the config file from config.example if there is
# none. Everything else runs from this repository. An existing file that isn't a
# link is moved aside to *.orig.
set -eu
repo=$(cd "$(dirname "$0")" && pwd)
config_home=${XDG_CONFIG_HOME:-$HOME/.config}/gecko-distcc

link() {
    target=$1
    link=$2
    mkdir -p "$(dirname "$link")"
    if test -e "$link" && ! test -L "$link"; then
        mv -- "$link" "$link.orig"
        printf 'Moved %s to %s.orig\n' "$link" "$link"
    fi
    ln -sfn -- "$target" "$link"
}

link "$repo/bin/gecko-distcc" "$HOME/.local/bin/gecko-distcc"
link "$repo/mozconfigs/gecko-distcc" "$HOME/.mozconfigs/gecko-distcc"
if ! test -e "$config_home/config"; then
    mkdir -p "$config_home"
    cp "$repo/config.example" "$config_home/config"
    printf 'Created %s\n' "$config_home/config"
fi
printf 'Add workers with: gecko-distcc add HOST\n'
