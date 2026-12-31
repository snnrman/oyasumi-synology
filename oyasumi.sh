#!/bin/bash
# Oyasumi Synology. Run without arguments for a read-only preview.
set -u
set -o pipefail
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
export LC_ALL=C
umask 077

# Only DSM stores the quiet hours. The scheduled actions need no clock.
START=''
END=''
DEFAULTS=(DownloadStation SynologyPhotos PlexMediaServer CloudSync)

SYNOPKG=/usr/syno/bin/synopkg
SYSTEMCTL=/usr/bin/systemctl
TARGET=/usr/local/sbin/oyasumi.sh
STATE_DIR=/run/oyasumi-synology
CONFIG_DIR=/usr/local/etc/oyasumi-synology
PACKAGE_DIR=/var/packages
CONFIG_FILE=$CONFIG_DIR/packages.txt
PYTHON=/usr/bin/python3
FLOCK=/usr/bin/flock
DATE=/usr/bin/date
OWNER_UID=0

die() { printf '%s\n' "$*" >&2; exit 1; }
usage() {
    cat <<'HELP'
Oyasumi Synology
  menu             Choose packages and hours (t edits hours, s saves, q cancels)
  setup            Create missing DSM tasks and keep existing schedules
  hours            Show quiet hours in NAS local time
  hours FROM TO    Set HH:MM HH:MM and update both DSM tasks
  list             Print the selected package IDs
  available        Show installed packages, state and restrictions
  status           Show quiet hours, selected packages and pending restores
  add ID ...       Include installed packages in future pauses
  remove ID ...    Exclude packages from future pauses
  preview [HH:MM]  Show the plan without changing services (default)
  apply            Use DSM hours and current NAS time to pause or resume
  pause            Pause selected packages now (scheduled Start action)
  restore          Resume all packages paused by Oyasumi
  uninstall        Restore paused packages and remove both DSM tasks and this script
HELP
}
valid_time() { [[ $1 =~ ^([01][0-9]|2[0-3]):[0-5][0-9]$ ]]; }
valid_hours() { valid_time "$1" && valid_time "$2" && [[ $1 != "$2" ]]; }
in_window() {
    local start=$2 end=$3
    if [[ $start < $end ]]; then
        [[ ! $1 < $start && $1 < $end ]]
    else
        [[ ! $1 < $start || $1 < $end ]]
    fi
}

# Never evaluate systemctl output as shell code.
read_unit() {
    local row props
    load='' active='' enabled=''
    props=$("$SYSTEMCTL" show -p LoadState -p ActiveState -p UnitFileState "pkgctl-$1.service") || return 1
    while IFS= read -r row; do
        case "$row" in
            LoadState=*) load=${row#*=} ;;
            ActiveState=*) active=${row#*=} ;;
            UnitFileState=*) enabled=${row#*=} ;;
        esac
    done <<< "$props"
    [[ -n $load && -n $active ]]
}

wait_for() {
    local n
    for n in {0..10}; do
        read_unit "$1" && [[ $active == "$2" ]] && return 0
        (( n == 10 )) || sleep 1
    done
    return 1
}

handle() {
    local p=$1 mark="$STATE_DIR/$1.paused" expected
    printf '%s: ' "$p"
    if [[ $action == resume && ! -f $mark ]]; then
        echo 'skip (no pause marker)'
        return 0
    fi
    if ! read_unit "$p"; then echo 'cannot read service state' >&2; return 1; fi
    if [[ $load == not-found ]]; then
        echo 'skip (not installed)'
        if [[ $mode != preview ]]; then rm -f "$mark" || return 1; fi
        return 0
    fi
    if [[ $load != loaded ]]; then echo "unexpected load state: $load" >&2; return 1; fi
    if [[ $enabled != enabled ]]; then
        if [[ $enabled == disabled || $enabled == masked ]]; then
            echo "skip ($enabled)"
            if [[ $mode != preview ]]; then rm -f "$mark" || return 1; fi
            return 0
        fi
        echo "skip (unsupported unit state: $enabled)" >&2
        return 1
    fi
    if [[ $action == pause ]]; then expected=inactive; else expected=active; fi
    if [[ $active == "$expected" ]]; then
        echo "skip (already $active)"
        if [[ $mode != preview && $action == resume ]]; then rm -f "$mark" || return 1; fi
        return 0
    fi
    if [[ $active != active && $active != inactive ]]; then
        echo "skip ($active), retry later" >&2
        return 1
    fi
    if [[ $action == pause ]] && ! can_pause "$p"; then
        echo "skip ($reason)" >&2
        return 1
    fi
    if [[ $mode == preview ]]; then echo "would $action"; return 0; fi

    # Record intent before the call so an interrupted pause can be recovered.
    if [[ $action == pause ]]; then
        : > "$mark" || return 1
    fi
    if ! "$SYNOPKG" "$action" "$p"; then
        if [[ $action == pause ]] && read_unit "$p" && [[ $active == active ]]; then
            rm -f "$mark" || return 1
        fi
        echo "$p: $action failed" >&2
        return 1
    fi
    if ! wait_for "$p" "$expected"; then
        echo "$p: $action unconfirmed, check DSM and retry" >&2
        return 1
    fi
    if [[ $action == resume ]]; then rm -f "$mark" || return 1; fi
    echo "$p is $expected"
}

valid_id() { [[ $1 =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$ ]]; }
require_root() { (( EUID == OWNER_UID )) || die "Run $mode as root."; }

private_dir() {
    local dir=$1 permissions
    [[ -d $dir && -O $dir && ! -L $dir ]] || die "Unsafe or inaccessible directory $dir"
    permissions=$(stat -c '%a' "$dir" 2>/dev/null || stat -f '%Lp' "$dir")
    [[ $permissions == 700 ]] || die "Expected permissions 0700 on $dir"
}

lock() {
    require_root
    [[ -x $FLOCK ]] || die 'flock is required.'
    [[ -d $STATE_DIR ]] || mkdir -m 700 "$STATE_DIR" || die 'Cannot create state directory.'
    private_dir "$STATE_DIR"
    [[ ! -L $STATE_DIR/lock ]] || die 'Unsafe lock file.'
    exec 9>"$STATE_DIR/lock" || die 'Cannot open lock.'
    # A scheduled transition may coincide with a settings update.
    "$FLOCK" -n 9 || {
        [[ $mode == pause || $mode == restore || $mode == apply ]] && "$FLOCK" -w 90 9
    } || die 'Another run is in progress.'
    # A scheduled run may have been waiting while uninstall finished.
    [[ $0 != "$TARGET" || -f $TARGET ]] || die 'Oyasumi has been uninstalled.'
}

load_hours() {
    local line
    [[ -x $PYTHON ]] && line=$(scheduler) || return 1
    valid_hours "${line%% *}" "${line#* }" || return 1
    START=${line%% *}
    END=${line#* }
}

# Index loops also work for empty and sparse arrays on Bash 3.2 with nounset.
selected() {
    local i
    for i in "${!packages[@]}"; do
        [[ ${packages[i]} == "$1" ]] && return 0
    done
    return 1
}
select_id() { selected "$1" || packages+=("$1"); }
remove_id() {
    local i
    for i in "${!packages[@]}"; do
        if [[ ${packages[i]} == "$1" ]]; then unset 'packages[i]'; return 0; fi
    done
    return 0
}
print_selection() {
    local i
    for i in "${!packages[@]}"; do printf '%s\n' "${packages[i]}" || return 1; done
}

# One literal package ID per line. An existing empty file disables future pauses.
load_selection() {
    local id
    packages=()
    if [[ -e $CONFIG_DIR || -L $CONFIG_DIR ]]; then
        private_dir "$CONFIG_DIR"
    fi
    if [[ ! -e $CONFIG_FILE && ! -L $CONFIG_FILE ]]; then
        for id in "${DEFAULTS[@]}"; do
            valid_id "$id" || die 'Invalid default package ID.'
            select_id "$id"
        done
        return
    fi
    [[ -f $CONFIG_FILE && -O $CONFIG_FILE && -r $CONFIG_FILE && ! -L $CONFIG_FILE ]] ||
        die "Unsafe or unreadable file $CONFIG_FILE"
    while IFS= read -r id || [[ -n $id ]]; do
        id=${id%$'\r'}
        [[ -n $id ]] || continue
        valid_id "$id" || die "Invalid ID in $CONFIG_FILE. Use restore for recovery."
        select_id "$id"
    done < "$CONFIG_FILE" || die "Cannot read $CONFIG_FILE"
}

# Read DSM's task files and crontab for identification and verification.
# All edits go through Task Scheduler. No arguments means read only.
scheduler() {
    "$PYTHON" -I -B - "$@" <<'PY'
import base64
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

TASKS = Path("/usr/syno/etc/synoschedule.d/root")
CRON = Path("/etc/crontab")
API = "/usr/syno/bin/synowebapi"
SCHEDTASK = "/usr/syno/bin/synoschedtask"
NAMES = ("Oyasumi Synology - Start", "Oyasumi Synology - End")
COMMANDS = dict(zip(NAMES, ("/bin/bash /usr/local/sbin/oyasumi.sh pause",
                           "/bin/bash /usr/local/sbin/oyasumi.sh restore")))


def read_tasks(allow_disabled=False):
    pair = {}
    commands = {base64.b64encode(cmd.encode()).decode() for cmd in COMMANDS.values()}
    for path in TASKS.glob("*.task"):
        fields = dict(line.split("=", 1) for line in path.read_text(errors="replace").splitlines()
                      if "=" in line)
        name = fields.get("name")
        if name not in NAMES:
            if fields.get("cmd") in commands:
                raise ValueError("An Oyasumi command already runs under a different task name.")
            continue
        command = COMMANDS[name]
        required = {"id": path.stem, "owner": "0",
                    "app": "SYNO.SDS.TaskScheduler.Script", "type": "daily",
                    "week": "1111111", "repeat hour": "0", "repeat min": "0",
                    "cmd": base64.b64encode(command.encode()).decode(), "cmdArgv": ""}
        extra = json.loads(fields["app args"])
        states = ("enabled", "disabled") if allow_disabled else ("enabled",)
        if (name in pair or not path.stem.isdigit() or path.is_symlink()
                or path.stem != str(int(path.stem)) or fields.get("state") not in states
                or any(fields.get(k) != v for k, v in required.items())
                or not isinstance(extra, dict) or extra.get("script") != command):
            raise ValueError("Unexpected or duplicate DSM task: " + name)
        schedule = dict(date_type=0, week_day="0,1,2,3,4,5,6", repeat_date=1001,
                        monthly_week=[], repeat_hour=0, repeat_min=0,
                        repeat_hour_store_config=json.loads(fields["repeat hour store config"]),
                        repeat_min_store_config=json.loads(fields["repeat min store config"]),
                        hour=int(fields["run hour"]), minute=int(fields["run min"]),
                        last_work_hour=int(fields["last work hour"]))
        pair[name] = dict(id=int(path.stem), name=name, owner="root", real_owner="root",
                          enable=fields["state"] == "enabled", schedule=schedule, extra=extra)
    return pair


def read_pair():
    pair = read_tasks()
    for name in NAMES:
        if name not in pair:
            raise ValueError("Missing daily root task: " + name)
    return [pair[name] for name in NAMES]


def at_time(task, value):
    hour, minute = map(int, value.split(":"))
    return dict(task, schedule=dict(task["schedule"], hour=hour, minute=minute, last_work_hour=hour))


def cron_rows(task_id):
    key = ["/usr/syno/bin/synoschedtask", "--run", "id=" + str(task_id)]
    return [line.split()[:-3] for line in CRON.read_text().splitlines() if line.split()[-3:] == key]


def cron_matches(task):
    schedule = task["schedule"]
    return cron_rows(task["id"]) == [[str(schedule["minute"]), str(schedule["hour"]), "*", "*", "*", "root"]]


def verify(expected):
    # DSM can publish its task definitions before it refreshes crontab.
    for _ in range(24):
        if all(cron_matches(task) for task in expected) and read_pair() == expected:
            return
        time.sleep(0.125)
    raise RuntimeError("DSM task or cron verification failed.")


def set_task(task, method="set"):
    args = [k + "=" + (v if isinstance(v, str) else json.dumps(v, separators=(",", ":")))
            for k, v in task.items()]
    proc = subprocess.run([API, "--exec", "api=SYNO.Core.TaskScheduler.Root",
                           "method=" + method, "version=4", *args], capture_output=True, timeout=20)
    # Some builds print the request before the result.
    text = proc.stdout.decode(errors="replace")
    offset, result = 0, {}
    while True:
        pos = text.find("{", offset)
        if pos < 0:
            break
        try:
            obj, offset = json.JSONDecoder().raw_decode(text, pos)
        except ValueError:
            offset = pos + 1
            continue
        if "success" in obj:
            result = obj
    if proc.returncode or result.get("success") is not True:
        raise RuntimeError("DSM rejected " + method + " for " + task["name"])
    return result.get("data")


def times(pair):
    verify(pair)
    return ["{hour:02d}:{minute:02d}".format(**task["schedule"]) for task in pair]


def default_task(name, hour):
    schedule = dict(date_type=0, week_day="0,1,2,3,4,5,6", hour=hour, minute=0,
                    repeat_hour=0, repeat_min=0, last_work_hour=hour, repeat_date=1001,
                    monthly_week=[], repeat_min_store_config=[],
                    repeat_hour_store_config=list(range(1, 24)))
    extra = dict(notify_enable=False, notify_mail="", notify_if_error=False, script=COMMANDS[name])
    return dict(name=name, owner="root", real_owner="root", enable=True, schedule=schedule, extra=extra)


def delete_task(task):
    tid = task["id"]
    result = subprocess.run([SCHEDTASK, "--del", "id=" + str(tid)],
                            capture_output=True, timeout=20)
    if result.returncode:
        raise RuntimeError("Could not remove " + task["name"])
    for _ in range(24):
        if not (TASKS / (str(tid) + ".task")).exists() and not cron_rows(tid):
            return
        time.sleep(0.125)
    raise RuntimeError("Could not confirm removal of " + task["name"])


def uninstall_tasks(check_only=False):
    if not TASKS.is_dir() or not CRON.is_file() or not os.access(SCHEDTASK, os.X_OK):
        raise RuntimeError("Cannot verify DSM Task Scheduler. No tasks removed.")
    pending = read_tasks(allow_disabled=True)
    if check_only:
        return
    # Stop future pauses first. If deletion fails, leave the script for a retry.
    for name in NAMES:
        if name not in pending:
            continue
        if read_tasks(allow_disabled=True) != pending:
            raise RuntimeError("DSM tasks changed during uninstall. Check Task Scheduler.")
        delete_task(pending.pop(name))
        print("Removed " + name)
    if read_tasks(allow_disabled=True):
        raise RuntimeError("Oyasumi tasks still exist. Check DSM Task Scheduler.")


def rollback_creation(attempted, original_ids):
    # Delete only an exact match for a new task requested by this run.
    for template, returned_id in reversed(attempted):
        task = read_tasks().get(template["name"])
        if task is None:
            continue
        tid = task["id"]
        if (tid in original_ids or task != dict(template, id=tid)
                or (returned_id is not None and str(tid) != str(returned_id))):
            raise RuntimeError("Task changed during setup. Check DSM Task Scheduler.")
        delete_task(task)


def setup():
    existing = read_tasks()
    if len(existing) < 2 and not all(cron_matches(task) for task in existing.values()):
        raise RuntimeError("Existing task does not match the active DSM schedule.")
    planned = [existing.get(name) or default_task(name, hour)
               for name, hour in zip(NAMES, (1, 9))]
    hours = [(task["schedule"]["hour"], task["schedule"]["minute"]) for task in planned]
    if hours[0] == hours[1] or any(not (0 <= h < 24 and 0 <= m < 60) for h, m in hours):
        raise ValueError("Choose distinct, valid Start and End times in DSM before installing.")
    original_ids = {int(p.stem) for p in TASKS.glob("*.task") if p.stem.isdigit()}
    attempted = []
    try:
        # Ensure a morning recovery task exists before enabling any new pause.
        for task in reversed(planned):
            if "id" in task:
                continue
            if read_tasks() != existing:
                raise RuntimeError("DSM tasks changed during setup.")
            if not os.access(SCHEDTASK, os.X_OK):
                raise RuntimeError("DSM synoschedtask is required to roll back new tasks.")
            attempted.append([task.copy(), None])
            data = set_task(dict(task, type="script"), method="create")
            if isinstance(data, dict):
                attempted[-1][1] = data.get("id")
            # Confirm the task and its active trigger before adding the next one.
            for _ in range(24):
                created = read_tasks().get(task["name"])
                if created and cron_matches(created):
                    break
                time.sleep(0.125)
            else:
                raise RuntimeError("Could not verify " + task["name"])
            returned_id = attempted[-1][1]
            if (created["id"] in original_ids or created != dict(task, id=created["id"])
                    or (returned_id is not None and str(created["id"]) != str(returned_id))):
                raise RuntimeError("Unexpected DSM task for " + task["name"])
            task["id"] = created["id"]
            attempted[-1][1] = task["id"]
            existing[task["name"]] = task
        start, end = times(planned)
    except Exception:
        try:
            rollback_creation(attempted, original_ids)
        except Exception as error:
            print("Rollback incomplete. Check DSM Task Scheduler.", error, file=sys.stderr)
        raise
    print("DSM tasks verified ({} created). Quiet hours {}-{} (NAS local time).".format(
        len(attempted), start, end))


def update(config, old_start, old_end, new_start, new_end, staged):
    before = read_pair()
    if times(before) != [old_start, old_end]:
        raise RuntimeError("DSM schedule changed. Reopen the menu.")
    after = [at_time(task, value) for task, value in zip(before, (new_start, new_end))]
    touched = []
    try:
        for index, task in enumerate(after):
            if task == before[index]:
                continue
            if read_pair()[index] != before[index]:
                raise RuntimeError("DSM task changed while saving.")
            touched.append(index)  # A failed API call can still change a task.
            set_task(task)
        verify(after)
        if staged:
            os.replace(staged, config / "packages.txt")
    except Exception:
        for index in reversed(touched):
            try:
                # Never overwrite a third-party edit while rolling back.
                current = read_pair()[index]
                if current == after[index] or (current == before[index] and not cron_matches(current)):
                    set_task(before[index])
            except Exception:
                pass  # Check the final state of both tasks below.
        try:
            verify(before)
        except Exception:
            print("Rollback incomplete. Check both tasks in DSM before the next run.", file=sys.stderr)
        raise


if __name__ == "__main__":
    try:
        if len(sys.argv) == 1:
            print(*times(read_pair()))
        else:
            # Finish the transaction if the SSH terminal closes during a save.
            for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, signal.SIG_IGN)
            if sys.argv[1:] == ["--setup"]:
                setup()
            elif sys.argv[1:] in (["--check-uninstall"], ["--uninstall"]):
                uninstall_tasks(check_only=sys.argv[1] == "--check-uninstall")
            else:
                update(Path(sys.argv[1]), *sys.argv[2:])
    except subprocess.TimeoutExpired:
        sys.exit("DSM task update timed out.")
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
        sys.exit(str(error))
PY
}

save_changes() {
    local new_start=$1 new_end=$2 staged_packages='' path current
    if [[ $mode == hours || -n $new_start ]]; then
        valid_hours "$new_start" "$new_end" || die 'Use distinct times in 24-hour HH:MM format.'
    fi
    if [[ $mode != hours ]]; then
        [[ -d $CONFIG_DIR ]] || mkdir -m 700 "$CONFIG_DIR" || die 'Cannot create config directory.'
        private_dir "$CONFIG_DIR"
        staged_packages=$(mktemp "$CONFIG_DIR/.packages.XXXXXX") || die 'Cannot stage configuration.'
        trap 'rm -f "$staged_packages"' EXIT
        print_selection > "$staged_packages" || die 'Cannot stage package IDs.'
    fi
    if [[ $new_start != "$START" || $new_end != "$END" ]]; then
        current=$("$DATE" +%H:%M) && valid_time "$current" || die 'Cannot read local time.'
        if ! in_window "$current" "$new_start" "$new_end"; then
            for path in "$STATE_DIR"/*.paused; do
                [[ ! -f $path ]] || die 'Packages are paused. Run restore before moving quiet hours outside the current time.'
            done
        fi
        [[ -x $PYTHON ]] || die 'Python 3 is required to update DSM tasks.'
        scheduler "$CONFIG_DIR" "$START" "$END" "$new_start" "$new_end" "$staged_packages" ||
            die 'Could not save quiet hours. Check both tasks in DSM.'
        printf 'DSM schedule updated to %s-%s (NAS local time).\n' "$new_start" "$new_end"
    elif [[ -n $staged_packages ]]; then
        mv -f "$staged_packages" "$CONFIG_FILE" || die 'Cannot save configuration.'
    else
        echo 'Quiet hours unchanged.'
    fi
    trap - EXIT
    if [[ -n $staged_packages ]]; then printf 'Saved %s packages. ' "${#packages[@]}"; fi
    echo 'No services changed.'
}

# read_unit must be called first. Recheck dependencies at bedtime after upgrades.
can_pause() {
    local id=$1 info="$PACKAGE_DIR/$1/INFO" deps rc
    reason=''
    if [[ ! -f $info || $load == not-found ]]; then reason='not installed'; return 1; fi
    if [[ $load != loaded ]]; then reason="unit $load"; return 1; fi
    if grep -Eiq '^[[:space:]]*(ctl_stop|startable)[[:space:]]*=[[:space:]]*"?no"?[[:space:]]*$' "$info"; then
        reason='DSM restricts start/stop'
        return 1
    else
        rc=$?
        if (( rc != 1 )); then reason='cannot read DSM metadata'; return 1; fi
    fi
    if ! deps=$("$SYNOPKG" list --name --depend-on "$id"); then
        reason='cannot verify dependencies'
        return 1
    fi
    if [[ -n $deps ]]; then
        reason="required by ${deps//$'\n'/, }"
        return 1
    fi
    return 0
}

add_id() {
    read_unit "$1" || die "Cannot read service state for $1."
    can_pause "$1" || die "Cannot add $1 ($reason)."
    select_id "$1"
}

# An uninstalled package can still be removed from an old selection.
inventory() {
    local dir id i detail
    hidden=0
    ids=()
    details=()
    for dir in "$PACKAGE_DIR"/*; do
        id=${dir##*/}
        [[ -f $dir/INFO ]] && valid_id "$id" || continue
        if ! read_unit "$id"; then
            detail='blocked - unknown service state'
        elif ! can_pause "$id"; then
            detail="blocked - $reason"
        else
            detail="$active ($enabled)"
            case "$id" in
                ContainerManager|Docker) detail+='  ! containers' ;;
                DhcpServer|DNSServer|VPNCenter|VPNPlusServer) detail+='  ! network' ;;
                OAuthService|DirectoryServer|SynologyDirectoryServer) detail+='  ! sign-in' ;;
                HyperBackup|ActiveBackup*|USBCopy) detail+='  ! backups' ;;
            esac
        fi
        if [[ $mode == menu && $detail == blocked* ]] && ! selected "$id"; then
            hidden=$((hidden+1))
            continue
        fi
        ids+=("$id")
        details+=("$detail")
    done
    for i in "${!packages[@]}"; do
        id=${packages[i]}
        if [[ ! -f $PACKAGE_DIR/$id/INFO ]]; then
            ids+=("$id")
            details+=('not installed')
        fi
    done
}

show_inventory() {
    local i id mark
    if [[ $mode == menu ]]; then
        printf '\nOyasumi Synology  |  [x] pause at night\n'
        if [[ -n $draft_start ]]; then
            printf 'Quiet hours  %s-%s (NAS local time)\n' "$draft_start" "$draft_end"
        else
            echo 'DSM schedule unavailable. Package selection still works.'
        fi
        if [[ $draft_start != "$START" || $draft_end != "$END" ]]; then
            echo 'Saving will also update the Start and End tasks in DSM.'
        fi
    else
        printf '%-30s %-8s %s\n' ID Selected State
    fi
    for i in "${!ids[@]}"; do
        id=${ids[i]}
        mark='[ ]'
        if selected "$id"; then mark='[x]'; fi
        if [[ $mode == menu ]]; then printf '%3d  ' "$((i+1))"; fi
        printf '%-30s %-8s %s\n' "$id" "$mark" "${details[i]}"
    done
    if (( hidden )); then printf '\n%d blocked packages hidden. Run available for details.\n' "$hidden"; fi
}

menu() {
    local choice id initial edited message='' from to
    local draft_start=$START draft_end=$END
    require_root
    initial=$(print_selection)
    inventory
    while true; do
        if [[ -t 0 && -t 1 && ${TERM:-dumb} != dumb ]]; then printf '\033[H\033[2J'; fi
        show_inventory
        if [[ -n $message ]]; then printf '%s\n' "$message"; message=''; fi
        printf '\nPackage number to toggle  |  t hours  |  s save  |  q cancel > '
        IFS= read -r choice || { echo 'Cancelled.'; return 0; }
        case $choice in
            q|Q) echo 'Cancelled.'; return 0 ;;
            t|T)
                if [[ -z $START ]]; then
                    message='Check Python 3 and the two daily tasks in DSM, then reopen the menu.'
                    continue
                fi
                printf 'Start HH:MM [%s] > ' "$draft_start"
                IFS= read -r from || { echo 'Cancelled.'; return 0; }
                printf 'End   HH:MM [%s] > ' "$draft_end"
                IFS= read -r to || { echo 'Cancelled.'; return 0; }
                from=${from:-$draft_start}
                to=${to:-$draft_end}
                if valid_hours "$from" "$to"; then
                    draft_start=$from
                    draft_end=$to
                else
                    message='Use distinct times in 24-hour HH:MM format. Hours unchanged.'
                fi
                continue ;;
            s|S)
                # No lock while waiting for input. Detect simultaneous edits.
                lock
                edited=$(print_selection)
                load_selection
                [[ $(print_selection) == "$initial" ]] || die 'Selection changed. Reopen menu.'
                while IFS= read -r id; do
                    [[ -n $id ]] || continue
                    if ! selected "$id"; then add_id "$id"; fi
                done <<< "$edited"
                packages=()
                while IFS= read -r id; do
                    [[ -n $id ]] && packages+=("$id")
                done <<< "$edited"
                save_changes "$draft_start" "$draft_end"
                return 0 ;;
        esac
        if [[ ! $choice =~ ^[1-9][0-9]{0,4}$ ]] || (( choice > ${#ids[@]} )); then
            message='Select a number from the list.'
            continue
        fi
        id=${ids[choice-1]}
        if selected "$id"; then
            remove_id "$id"
        elif read_unit "$id" && can_pause "$id"; then
            select_id "$id"
        else
            message="Unavailable: $id. Check the package state and dependencies."
        fi
    done
}

# Morning recovery is driven by pause markers, independent of today's config.
include_markers() {
    local path id
    for path in "$STATE_DIR"/*.paused; do
        [[ -f $path && ! -L $path ]] || continue
        id=${path##*/}
        id=${id%.paused}
        if ! valid_id "$id"; then
            echo 'Ignoring invalid pause marker.' >&2
            result=1
            continue
        fi
        select_id "$id"
    done
}

status() {
    local i id note schedule=unavailable
    if [[ -n $START ]]; then schedule="$START-$END"; fi
    printf 'Quiet hours %s | local time %s | selected %s\n' "$schedule" "$now" "${#packages[@]}"
    for i in "${!packages[@]}"; do
        id=${packages[i]}
        note=selected
        if [[ -f $STATE_DIR/$id.paused ]]; then note='paused by Oyasumi'; fi
        if read_unit "$id"; then
            printf '%-30s %-12s %s\n' "$id" "$active" "$note"
        else
            printf '%-30s unknown      %s\n' "$id" "$note"
        fi
    done
    local path
    for path in "$STATE_DIR"/*.paused; do
        [[ -f $path && ! -L $path ]] || continue
        id=${path##*/}
        id=${id%.paused}
        if valid_id "$id" && ! selected "$id"; then
            printf '%-30s paused by Oyasumi (removed, pending restore)\n' "$id"
        fi
    done
}

mode=${1-preview}
case "$mode" in
    preview) (( $# <= 2 )) || { usage; exit 2; } ;;
    hours) (( $# == 1 || $# == 3 )) || { usage; exit 2; } ;;
    add|remove) (( $# >= 2 )) || { usage; exit 2; } ;;
    apply|pause|restore|menu|list|available|status|setup|uninstall) (( $# == 1 )) || { usage; exit 2; } ;;
    -h|--help|help) usage; exit 0 ;;
    *) usage; exit 2 ;;
esac
case $mode in
    setup|uninstall)
        require_root
        [[ -f $TARGET && ! -L $TARGET && -O $TARGET && $0 -ef $TARGET ]] ||
            die "Run $mode from the installed Oyasumi script."
        if [[ $mode == uninstall ]]; then
            # Use the same lock order as install.sh, then hold both until exit.
            exec 8<"${TARGET%/*}" || die 'Cannot open installation directory.'
            "$FLOCK" -n 8 || die 'Another install or uninstall is in progress.'
        fi
        lock
        [[ -x $PYTHON && -x $SYSTEMCTL && -x $SYNOPKG ]] ||
            die 'DSM Python 3, systemctl and synopkg are required.'
        if [[ $mode == setup ]]; then
            scheduler --setup
            exit $?
        fi
        scheduler --check-uninstall || die 'Uninstall stopped. Check the tasks in DSM.'
        trap '' HUP INT TERM ;;
    apply|pause|restore|add|remove) lock ;;
    hours) if (( $# == 3 )); then lock; fi ;;
    preview|status)
        if [[ -d $STATE_DIR && ! -x $STATE_DIR ]]; then
            die "Run $mode as root to read existing pause markers."
        fi ;;
esac
case $mode in
    hours|preview|apply) load_hours || die 'Cannot read valid quiet hours. Check Python 3 and both DSM tasks.' ;;
    menu|status) load_hours || : ;;
esac
if [[ $mode == hours ]]; then
    if (( $# == 1 )); then printf '%s-%s (NAS local time)\n' "$START" "$END"
    else save_changes "$2" "$3"; fi
    exit 0
fi
[[ -x $SYSTEMCTL && -x $SYNOPKG ]] || die 'DSM systemctl and synopkg are required.'
action=resume
case $mode in
    pause) action=pause ;;
    preview|apply|status)
        now=$("$DATE" +%H:%M) || die 'Cannot read local time.'
        if [[ $mode == preview && $# == 2 ]]; then now=$2; fi
        valid_time "$now" || die 'Use 24-hour HH:MM format.'
        if [[ $mode != status ]] && in_window "$now" "$START" "$END"; then action=pause; fi ;;
esac
packages=()
if [[ $mode != restore && $mode != uninstall && ! ( $mode == apply && $action == resume ) ]]; then
    load_selection
fi
case $mode in
    list) print_selection; exit $? ;;
    available) inventory; show_inventory; exit 0 ;;
    status) status; exit 0 ;;
    menu) menu; exit $? ;;
    add|remove)
        shift
        for id in "$@"; do
            valid_id "$id" || die 'Invalid package ID. Run available for exact IDs.'
            if [[ $mode == add ]]; then
                add_id "$id"
            else
                remove_id "$id"
            fi
        done
        save_changes "$START" "$END"
        exit 0 ;;
esac
case $mode in
    restore|uninstall) echo 'Restore all packages paused by Oyasumi.' ;;
    pause) echo 'Pause selected packages now.' ;;
    *) printf '%s %s | quiet hours %s-%s | %s\n' "$mode" "$now" "$START" "$END" "$action" ;;
esac
result=0
if [[ $action == resume ]]; then include_markers; fi
for i in "${!packages[@]}"; do
    handle "${packages[i]}" || result=1
done
if [[ $mode == uninstall ]]; then
    (( result == 0 )) || die 'Restore failed. Tasks and script kept. Fix the issue and retry uninstall.'
    for mark in "$STATE_DIR"/*.paused; do
        [[ ! -e $mark && ! -L $mark ]] || die 'Unresolved pause marker. Tasks and script kept.'
    done
    scheduler --uninstall || die 'Task removal failed. Script kept. Check DSM and retry uninstall.'
    [[ -f $TARGET && ! -L $TARGET && -O $TARGET && $0 -ef $TARGET ]] ||
        die 'Installation changed. Script kept.'
    rm -- "$TARGET" || die 'Could not remove the installed script.'
    rm -f -- "$STATE_DIR/lock"
    rmdir "$STATE_DIR" 2>/dev/null || :
    echo 'Oyasumi Synology uninstalled. Saved package selections are kept for reinstall.'
fi
exit "$result"
