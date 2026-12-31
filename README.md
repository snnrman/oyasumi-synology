# Oyasumi Synology

[Инструкция на русском](README.ru.md)

**[Review the code before installing](AUDIT.md)** · [install.sh](install.sh) · [oyasumi.sh](oyasumi.sh) · [SHA256SUMS](SHA256SUMS) · [Tests](tests)

Pause selected Synology DSM packages at night and resume them in the morning. Two daily tasks run one Bash script. No stored credentials or background daemon are needed.

**DSM Task Scheduler stores the quiet hours.** Edit the times directly in DSM or through the Oyasumi menu. Both use the same two tasks.

Review the four default packages before the first run. They interrupt downloads and seeding (`DownloadStation`), photo access and uploads (`SynologyPhotos`), streaming (`PlexMediaServer`) and cloud sync (`CloudSync`). DSM can still write logs, flush its SSD cache, serve files and maintain RAID. Silence and HDD hibernation are not guaranteed.

> **Use Oyasumi Synology at your own risk.** The installer and scheduled tasks run as root. Pausing packages can interrupt backups, sync or access to your NAS. Back up important data before installing.

## Install

Connect to your NAS over SSH. This command downloads both scripts from **v0.1.0** and verifies their SHA-256 checksums before invoking `sudo`. The installer uses only the local files. To inspect them first, follow the [manual review steps](AUDIT.md).

```bash
/bin/bash -c 'set -e; d=$(mktemp -d /tmp/oyasumi.XXXXXXXX); trap "rm -f -- $d/install.sh $d/oyasumi.sh; rmdir $d" EXIT; cd "$d"; for f in install.sh oyasumi.sh; do curl -qfsS --max-time 60 "https://raw.githubusercontent.com/snnrman/oyasumi-synology/v0.1.0/$f" -o "$f"; done; printf "%s\n" "39a613529e8a207e8224216cf6d2951e531619a85329a9f26e61f3563077fd85  install.sh" "c15bebdd80f224a74f3db9170da12c99c6bd7b39600a06ce3e04049aa36c02f7  oyasumi.sh" | sha256sum -c -; sudo /bin/bash ./install.sh'
```

## Automatic schedule

The installer creates and enables two daily tasks in DSM Task Scheduler. Both run as **root** using the NAS clock. Installation itself leaves applications running.

| Task | Default time | Action |
| --- | --- | --- |
| `Oyasumi Synology - Start` | `01:00` | `pause` pauses selected packages that are enabled and running. |
| `Oyasumi Synology - End` | `09:00` | `restore` resumes packages marked by Oyasumi. |

Reinstalling preserves your package selection and custom times without creating duplicates. If a task is missing, reinstall or run `sudo /usr/local/sbin/oyasumi.sh setup` to recreate it at its default time. Setup stops if a task with either name is disabled or incompatible.

**Running either task manually takes effect immediately**, regardless of the time.

## Choose packages and hours

```bash
sudo /usr/local/sbin/oyasumi.sh menu
```

- Enter a package number and press **Enter** to toggle it. The menu hides unselected packages that cannot be paused. Use `available` to see why.
- Enter **t** to edit the start and end times. Press **Enter** at either prompt to keep its current value.
- Enter **s** to save changes and update both DSM tasks if the hours changed. Enter **q** to discard changes.

**Check packages marked `!` carefully.** Pausing them can cut off access to the NAS, interrupt backups or stop containerized applications.

### Change hours from the shell

Without arguments, `hours` reads the current Start and End times from **DSM Task Scheduler** and displays them without making changes.

```bash
sudo /usr/local/sbin/oyasumi.sh hours
```

With two times, `hours` updates both tasks **directly in DSM Task Scheduler**. This example sets Start to 23:15 and End to 08:55 the next morning.

```bash
sudo /usr/local/sbin/oyasumi.sh hours 23:15 08:55
```

Use two different times in 24-hour `HH:MM` format. Saving a schedule leaves services unchanged. **If packages are paused and the new interval excludes the current time, run `restore` first.** This also applies when editing directly in DSM. Moving the end time into the past can leave packages paused until the next day.

Reading the hours requires `/usr/bin/python3` (3.8+) and access to DSM 7.4.1 Task Scheduler data. If the schedule is unavailable, `hours`, `preview` and `apply` report an error. You can still choose packages in `menu` and check their state with `status`.

Saving hours through Oyasumi also requires DSM's local `synowebapi`. If an update fails, Oyasumi attempts to roll back. Check both tasks in DSM after an error.

### Package commands

| Command after `sudo /usr/local/sbin/oyasumi.sh` | Purpose |
| --- | --- |
| `available` | Show all installed packages, selections, service states and reasons for exclusions. |
| `list` | Print selected IDs, one per line. |
| `status` | Show quiet hours, selected package states and pause markers. |
| `add StorageAnalyzer` | Include Storage Analyzer if installed and eligible. |
| `remove CloudSync PlexMediaServer` | Exclude two packages from future pauses. |

Use exact, case-sensitive IDs. Both `add` and `remove` accept multiple IDs. When adding a package and before pausing it, Oyasumi checks for missing packages, `ctl_stop=no`, `startable=no` and installed packages that depend on it. Any of these conditions blocks the pause.

Manage `/usr/local/etc/oyasumi-synology/packages.txt` through the script. It stores one ID per line. A missing file selects the four defaults. An empty file selects nothing. Removing a paused package from the list still lets it resume in the morning.

## Preview and recovery

```bash
sudo /usr/local/sbin/oyasumi.sh preview 01:00
sudo /usr/local/sbin/oyasumi.sh preview 09:00
```

Substitute your own times. Preview leaves services unchanged and defaults to the current time.

For a **manual** run that follows the current DSM schedule, use `sudo /usr/local/sbin/oyasumi.sh apply`. It chooses `pause` during quiet hours and `restore` outside them. After the first night, check [Task Scheduler](https://kb.synology.com/en-ca/DSM/help/DSM/AdminCenter/system_taskscheduler?version=7), Package Center and `status`.

Use `restore` if you missed the morning run or need an app back now.

```bash
sudo /usr/local/sbin/oyasumi.sh restore
```

Recovery reads markers in `/run/oyasumi-synology` even if the package list is damaged. Packages already stopped before quiet hours or disabled in DSM stay off. A failed resume keeps its marker. Check Package Center and retry `restore`.

A reboot clears the markers and DSM uses its normal startup settings. After an overnight reboot, run `apply` once packages have started to pause them again.

## Uninstall

Run this command on the NAS to resume packages paused by Oyasumi, remove its Start and End tasks from DSM Task Scheduler and delete the installed script.

```bash
sudo /usr/local/sbin/oyasumi.sh uninstall
```

Oyasumi keeps your package selection in `/usr/local/etc/oyasumi-synology/packages.txt` for future installations. If a package fails to resume or DSM cannot remove a task, the script stays installed. Resolve the error and run the same command again.

## Investigate disk activity

Run the optional [observer](tools/observe.py) from a trusted copy on the NAS with Python 3.8+.

```bash
sudo /usr/bin/python3 -I -B tools/observe.py --seconds 120 --interval 5
```

It prints per-drive IOPS, read/write rates in KiB/s, flashcache write-back in KiB when available and up to three busy processes. Process rates cover all devices and only processes seen at both samples. Cached writes may reach disk later. SSH and monitoring can themselves wake disks.

## Tests

From the project directory on Linux or macOS with Bash and Python 3.9+, run the tests using simulated services and disk counters.

```sh
python3 -B -m unittest discover -s tests -v
```

Independent community utility. No affiliation with Synology.
