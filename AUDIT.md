# Review Oyasumi Synology v0.1.0 before installing

[Русский](AUDIT.ru.md) · [Usage](README.md)

The installer and scheduled tasks run as **root**. A modified script could read or change anything on the NAS. Back up important data first. This guide helps you check the code yourself. It does not certify the release.

## 1. Download without running the scripts

Connect to the NAS over SSH as a regular user. The block below creates a private directory and stays there. It downloads three files from GitHub without `sudo` and runs only the checksum check on the downloaded files.

```bash
review=$(mktemp -d /tmp/oyasumi-v0.1.0.XXXXXXXX) && cd "$review" && (
    base=https://raw.githubusercontent.com/snnrman/oyasumi-synology/v0.1.0
    for file in install.sh oyasumi.sh SHA256SUMS; do
        /usr/bin/curl -qfsS --max-time 60 -o "$file" "$base/$file" || exit 1
    done
    /usr/bin/sha256sum -c SHA256SUMS
)
```

Stop on any error or if either script lacks an `OK` result. [SHA256SUMS](https://github.com/snnrman/oyasumi-synology/blob/v0.1.0/SHA256SUMS) comes from the same source as the scripts. A match confirms consistency with that file. Anyone able to replace both scripts and checksums could still make them match. This check provides neither a signature nor an independent audit.

## 2. Read both local files

Open [install.sh](https://github.com/snnrman/oyasumi-synology/blob/v0.1.0/install.sh) and [oyasumi.sh](https://github.com/snnrman/oyasumi-synology/blob/v0.1.0/oyasumi.sh) in a text viewer. Include the Python code inside `scheduler()`.

```bash
more ./install.sh
more ./oyasumi.sh
```

| Area | What to check |
| --- | --- |
| Installation | `install.sh` checks the adjacent `oyasumi.sh` against its embedded SHA-256, checks Bash syntax, installs it as `/usr/local/sbin/oyasumi.sh` with mode `0700` and runs `setup`. This step needs no download and does not pause apps. |
| DSM tasks | `/usr/bin/python3` reads `/usr/syno/etc/synoschedule.d/root/*.task` to identify tasks. This includes other root tasks, their commands and notification fields. It reads `/etc/crontab` for verification. Changes go through local `/usr/syno/bin/synowebapi` (`create`, `set`) and `/usr/syno/bin/synoschedtask --del` for rollback or removal. Oyasumi never edits cron directly. |
| Package services | `/usr/bin/systemctl show` reads `pkgctl-<ID>.service` state. Oyasumi checks `/var/packages/<ID>/INFO` and dependencies with `/usr/syno/bin/synopkg list --name --depend-on`. It changes service state with `synopkg pause` and `synopkg resume`. |
| Local state | `/usr/local/etc/oyasumi-synology/packages.txt` stores selected IDs. Without it, the defaults are DownloadStation, SynologyPhotos, PlexMediaServer and CloudSync. DSM holds the hours. `/run/oyasumi-synology/` holds the lock and temporary `*.paused` markers. Reboot clears them. |

Neither script downloads updates or contains telemetry. Only `sudo` may prompt for a password. The scripts do not request or store it.

Pausing packages may interrupt NAS access, backups or transfers. Resumed apps may reconnect to external services. Treat task files as private. The [tests](https://github.com/snnrman/oyasumi-synology/tree/v0.1.0/tests) use simulated services. The optional [disk observer](https://github.com/snnrman/oyasumi-synology/blob/v0.1.0/tools/observe.py) runs separately and is not installed.

## 3. Install only if satisfied

Run this separately from the same reviewed directory.

```bash
sudo /bin/bash ./install.sh
```

## 4. Check the result independently

```bash
sudo cmp ./oyasumi.sh /usr/local/sbin/oyasumi.sh
```

No output and exit status 0 mean the files match byte for byte. In **DSM → Control Panel → Task Scheduler**, inspect both enabled daily root tasks. Existing custom times are preserved.

| Task | Default NAS time | Exact command |
| --- | --- | --- |
| `Oyasumi Synology - Start` | `01:00` | `/bin/bash /usr/local/sbin/oyasumi.sh pause` |
| `Oyasumi Synology - End` | `09:00` | `/bin/bash /usr/local/sbin/oyasumi.sh restore` |

Check Package Center after each run. Running a task manually acts immediately.

## Uninstall

```bash
sudo /usr/local/sbin/oyasumi.sh uninstall
```

This first attempts to resume marked packages, then removes both tasks and the installed script. Packages and the saved selection remain. Check Task Scheduler and Package Center, especially if removal reports an error.
