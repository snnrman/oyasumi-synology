#!/bin/bash
# Install the local copy of oyasumi.sh and set up DSM tasks. No downloads.
set -euo pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
export LC_ALL=C
umask 077

DEST_DIR=/usr/local/sbin
OWNER_UID=0
SHA256SUM=/usr/bin/sha256sum
FLOCK=/usr/bin/flock
BASH_BIN=/bin/bash
SHA256=c15bebdd80f224a74f3db9170da12c99c6bd7b39600a06ce3e04049aa36c02f7

die() { printf 'Oyasumi: %s\n' "$*" >&2; exit 1; }
permissions() { stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1"; }
check_dir() {
    local mode
    [[ -d $1 && ! -L $1 && -O $1 ]] || die "Unsafe installation directory $1"
    mode=$(permissions "$1")
    (( (8#$mode & 022) == 0 )) || die "Directory writable by others: $1"
}

(( $# == 0 )) || die 'Run install.sh without arguments from a reviewed copy of the project.'
(( EUID == OWNER_UID )) || die 'Run the installer as root.'
[[ -x $SHA256SUM ]] || die 'sha256sum is required.'
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
source_file=$source_dir/oyasumi.sh
[[ -f $source_file && ! -L $source_file ]] || die 'Expected a regular oyasumi.sh file next to install.sh.'
check_dir "${DEST_DIR%/*}"
if [[ ! -e $DEST_DIR && ! -L $DEST_DIR ]]; then
    mkdir -m 755 "$DEST_DIR"
fi
check_dir "$DEST_DIR"
# Serialize installs without leaving a lock file in the executable directory.
exec 8<"$DEST_DIR"
"$FLOCK" -n 8 || die 'Cannot lock the installation directory. Is another install running?'
dest=$DEST_DIR/oyasumi.sh
if [[ -L $dest || ( -e $dest && ( ! -f $dest || ! -O $dest ) ) ]]; then
    die "Unsafe destination $dest"
fi

# Verify the exact bytes that will be installed, on the destination filesystem.
tmp=$(mktemp "$DEST_DIR/.oyasumi.XXXXXXXX")
trap 'rm -f -- "$tmp"' EXIT
trap 'exit 1' HUP INT TERM
cat -- "$source_file" > "$tmp" || die 'Cannot stage the local oyasumi.sh.'
printf '%s  %s\n' "$SHA256" "$tmp" | "$SHA256SUM" -c - ||
    die 'Checksum mismatch. Use install.sh and oyasumi.sh from the same verified version.'
/bin/bash -n "$tmp" || die 'Invalid shell script.'

# Finish setup or rollback even if the SSH terminal disconnects.
trap '' HUP INT TERM
changed=0
backup=$tmp.previous
if [[ ! -f $dest ]] || ! cmp -s "$tmp" "$dest" || [[ $(permissions "$dest") != 700 ]]; then
    chmod 700 "$tmp"
    if [[ -f $dest ]]; then ln "$dest" "$backup"; fi
    if ! mv -f "$tmp" "$dest"; then
        rm -f -- "$backup"
        die 'Could not install the new executable.'
    fi
    changed=1
fi

# Also repair a missing task when the installed script is already current.
if ! "$BASH_BIN" "$dest" setup; then
    if (( changed )); then
        if [[ -f $backup ]]; then
            mv -f "$backup" "$dest" || die "Restore the previous script from $backup"
        else
            rm -f -- "$dest"
        fi
    fi
    die 'Setup failed. Check DSM Task Scheduler.'
fi
rm -f -- "$backup"
printf 'Oyasumi Synology is ready. To review packages and quiet hours, run\nsudo %s menu\n' "$dest"
