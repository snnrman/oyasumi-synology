"""Exercise a private copy of oyasumi.sh against simulated DSM services."""

import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "oyasumi.sh"
PACKAGES = ("DownloadStation", "SynologyPhotos", "PlexMediaServer", "CloudSync")
INSTALLED = PACKAGES + ("MediaServer",)

# Each stub uses files next to its executable as a simulated clock or service state.
STUB = r"""#!/bin/bash
set -eu
cd "$(dirname "$0")"
case "${0##*/}" in
    date)
        [[ $1 == +%H:%M ]]
        cat clock ;;
    flock)
        [[ $# == 2 && $1 == -n ]] || exit 2
        echo "lock $2" >> events
        case "$2" in
            8) : <&8; [[ ! -f install-busy ]] ;;
            9) : >&9; [[ ! -f busy ]] ;;
            *) exit 2 ;;
        esac ;;
    python3)
        # Consume the embedded program as data. Never run the real DSM helper.
        cat >/dev/null
        [[ $1 == -I && $2 == -B && $3 == - ]] || exit 2
        if [[ $# == 3 ]]; then
            [[ -f clock-dsm ]] || exit 1
            cat clock-dsm
            exit 0
        fi
        if [[ $# == 4 ]]; then
            echo "$4" >> events
            [[ -f oyasumi.sh ]] || exit 2
            case "$4" in
                --check-uninstall) [[ ! -f fail-check-uninstall ]] || exit 1 ;;
                --uninstall)
                    [[ ! -f fail-uninstall ]] || exit 1
                    rm -f clock-dsm ;;
                *) exit 2 ;;
            esac
            exit 0
        fi
        [[ $# == 9 && $4 == "$PWD/config" ]] || exit 2
        [[ -f clock-dsm && $(cat clock-dsm) == "$5 $6" ]] || exit 1
        staged=no
        if [[ -n $9 ]]; then
            [[ -f $9 && $9 == "$4/"* ]] || exit 2
            staged=yes
        fi
        printf '%s %s %s %s %s\n' "$5" "$6" "$7" "$8" "$staged" >> sync-log
        [[ ! -f fail-sync ]] || exit 1
        printf '%s %s\n' "$7" "$8" > clock-dsm
        if [[ -n $9 ]]; then mv "$9" "$4/packages.txt"; fi ;;
    systemctl)
        [[ $1 == show ]]
        unit=${!#}
        [[ $unit == pkgctl-*.service ]]
        pkg=${unit#pkgctl-}
        cat "${pkg%.service}.unit" ;;
    synopkg)
        if [[ $1 == list ]]; then
            [[ $# == 4 && $2 == --name && $3 == --depend-on ]] || exit 2
            [[ ! -f "fail-list-$4" ]] || exit 1
            if [[ -f "dependents-$4" ]]; then cat "dependents-$4"; fi
            exit 0
        fi
        printf '%s %s\n' "$1" "$2" >> calls
        printf '%s %s\n' "$1" "$2" >> events
        [[ ! -f "fail-$1-$2" ]] || exit 1
        case "$1" in
            pause)  status=inactive ;;
            resume)
                status=active
                if [[ -f "stuck-$2" ]]; then status=activating; fi ;;
            *) exit 2 ;;
        esac
        printf 'LoadState=loaded\nActiveState=%s\nUnitFileState=enabled\n' "$status" > "$2.unit" ;;
    *) exit 2 ;;
esac
"""


class OyasumiTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=SOURCE.parent / "tests")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.script = self.work / "oyasumi.sh"
        self.state = self.work / "run"
        self.config = self.work / "config" / "packages.txt"
        self.dsm_clock = self.work / "clock-dsm"
        self.dsm_clock.write_text("01:00 09:00\n")
        self.sync_log = self.work / "sync-log"
        self.packages = self.work / "packages"
        self.calls = self.work / "calls"
        self.calls.touch()
        self.events = self.work / "events"

        source = SOURCE.read_text()
        # Abort before running anything if production paths or their format change.
        paths = {
            "TARGET": self.script,
            "STATE_DIR": self.state,
            "CONFIG_DIR": self.config.parent,
            "PACKAGE_DIR": self.packages,
        }
        for key, path in (
            ("SYNOPKG", "/usr/syno/bin/synopkg"),
            ("SYSTEMCTL", "/usr/bin/systemctl"),
            ("DATE", "/usr/bin/date"),
            ("FLOCK", "/usr/bin/flock"),
            ("PYTHON", "/usr/bin/python3"),
            ("TARGET", "/usr/local/sbin/oyasumi.sh"),
            ("STATE_DIR", "/run/oyasumi-synology"),
            ("CONFIG_DIR", "/usr/local/etc/oyasumi-synology"),
            ("PACKAGE_DIR", "/var/packages"),
            ("OWNER_UID", "0"),
        ):
            if key == "OWNER_UID":
                target = str(os.getuid())
            elif key in paths:
                target = str(paths[key])
            else:
                stub = self.work / Path(path).name
                stub.write_text(STUB)
                stub.chmod(0o700)
                target = str(stub)
            old = f"{key}={path}\n"
            self.assertEqual(source.count(old), 1, key)
            source = source.replace(old, f"{key}={shlex.quote(target)}\n")
        # State changes are deterministic in the stubs. Skip polling delays.
        self.script.write_text(source.replace("sleep 1", ":"))
        self.script.chmod(0o700)
        for package in INSTALLED:
            path = self.packages / package
            path.mkdir(parents=True)
            (path / "INFO").write_text(f'package="{package}"\n')
            self.service(package, "active")

    def service(self, package, status, enabled="enabled", load="loaded"):
        (self.work / f"{package}.unit").write_text(
            f"LoadState={load}\nActiveState={status}\nUnitFileState={enabled}\n"
        )

    def invoke(self, *args, at="01:00", success=True, stdin="", script=None):
        executable = script or self.script
        self.assertEqual(executable.resolve().parent, self.work.resolve())
        self.events.write_text("")
        (self.work / "clock").write_text(at + "\n")
        result = subprocess.run(
            ["/bin/bash", str(executable), *args],
            cwd=self.work,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            text=True,
            input=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=15,
        )
        self.assertEqual(result.returncode == 0, success, result.stdout)
        return result.stdout

    def expect(self, action=None, packages=PACKAGES):
        calls = self.calls.read_text().splitlines()
        expected = [f"{action} {p}" for p in packages] if action else []
        self.assertCountEqual(calls, expected)
        self.calls.write_text("")

    def expect_inventory(self):
        rows = [line.split()[0] for line in self.invoke("available").splitlines() if line.strip()]
        if rows and rows[0].lower() in ("id", "package"):
            rows.pop(0)
        self.assertCountEqual(rows, INSTALLED)

    def test_preview_is_read_only(self):
        for args in ((), ("preview",), ("preview", "08:59")):
            output = self.invoke(*args)
            for package in PACKAGES:
                self.assertIn(package, output)
            self.expect()
            self.assertFalse(self.state.exists())
            self.assertFalse(self.config.parent.exists())

    def test_inventory_is_read_only(self):
        self.assertCountEqual(self.invoke("list").splitlines(), PACKAGES)
        self.expect_inventory()
        self.assertFalse(self.config.parent.exists())
        self.assertFalse(self.state.exists())
        self.expect()

    def test_menu_saves_multiple_toggles(self):
        # In C locale, CloudSync is first and MediaServer is third.
        self.invoke("menu", stdin="1\n3\ns\n")
        selected = [p for p in INSTALLED if p != "CloudSync"]
        self.assertCountEqual(self.config.read_text().splitlines(), selected)
        self.assertCountEqual(self.invoke("list").splitlines(), selected)
        self.assertFalse(self.sync_log.exists())
        self.expect()

    def test_menu_quit_discards_changes(self):
        self.invoke("remove", "SynologyPhotos")
        before = self.config.read_bytes()
        self.invoke("menu", stdin="2\n3\nt\n23:15\n08:55\nq\n")
        self.assertEqual(self.config.read_bytes(), before)
        self.assertEqual(self.dsm_clock.read_text(), "01:00 09:00\n")
        self.assertFalse(self.sync_log.exists())
        self.expect()

    def test_hours_query_is_read_only(self):
        output = self.invoke("hours", at="13:30")
        self.assertIn("01:00", output)
        self.assertIn("09:00", output)
        self.assertFalse(self.config.parent.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.sync_log.exists())
        self.expect()

    def test_missing_schedule_blocks_only_time_dependent_operations(self):
        self.dsm_clock.unlink()
        for args in (("preview",), ("preview", "02:30"), ("apply",), ("hours",)):
            with self.subTest(args=args):
                self.invoke(*args, success=False)
                self.expect()
        self.invoke("menu", stdin="1\ns\n")
        selected = [p for p in PACKAGES if p != "CloudSync"]
        self.assertCountEqual(self.invoke("list").splitlines(), selected)
        status = self.invoke("status")
        for package in selected:
            self.assertIn(package, status)
        self.assertFalse(self.dsm_clock.exists())
        self.assertFalse(self.sync_log.exists())
        self.expect()

    def test_manual_pause_and_restore_need_neither_schedule_nor_python(self):
        self.dsm_clock.unlink()
        (self.work / "python3").unlink()
        self.invoke("pause", at="13:30")
        self.expect("pause")
        self.invoke("pause", at="13:31")
        self.expect()
        self.invoke("restore", at="02:15")
        self.expect("resume")
        self.assertFalse(self.dsm_clock.exists())

    def test_uninstall_restores_marked_services_before_removing_tasks(self):
        self.service("PlexMediaServer", "inactive")
        marked = ["CloudSync", "DownloadStation", "SynologyPhotos"]
        self.invoke("pause")
        self.expect("pause", marked)
        self.invoke("remove", "CloudSync")
        before = self.config.read_bytes()
        neighbors = [self.work / "other.sh", self.config.parent / "other.txt", self.state / "other"]
        for path in neighbors:
            path.write_bytes(b"untouched")
        self.invoke("uninstall")
        events = self.events.read_text().splitlines()
        self.assertEqual(events[:3], ["lock 8", "lock 9", "--check-uninstall"])
        self.assertCountEqual(events[3:-1], [f"resume {p}" for p in marked])
        self.assertEqual(events[-1], "--uninstall")
        self.expect("resume", marked)
        self.assertFalse(any(self.state.glob("*.paused")))
        self.assertFalse(self.script.exists())
        self.assertFalse(self.dsm_clock.exists())
        self.assertEqual(self.config.read_bytes(), before)
        for path in neighbors:
            self.assertEqual(path.read_bytes(), b"untouched")

    def test_uninstall_ignores_damaged_package_selection(self):
        self.invoke("remove", "CloudSync")
        self.invoke("pause")
        self.expect("pause", PACKAGES[:-1])
        self.config.write_text("invalid package ID\n")
        self.invoke("uninstall")
        self.expect("resume", PACKAGES[:-1])
        self.assertFalse(self.script.exists())
        self.assertFalse(self.dsm_clock.exists())
        self.assertEqual(self.config.read_text(), "invalid package ID\n")

    def test_uninstall_preflight_failure_leaves_everything_paused(self):
        self.invoke("pause")
        self.expect("pause")
        before = self.script.read_bytes()
        (self.work / "fail-check-uninstall").touch()
        self.invoke("uninstall", success=False)
        self.expect()
        self.assertEqual(self.events.read_text().splitlines(), ["lock 8", "lock 9", "--check-uninstall"])
        self.assertCountEqual([p.stem for p in self.state.glob("*.paused")], PACKAGES)
        self.assertEqual(self.script.read_bytes(), before)
        self.assertEqual(self.dsm_clock.read_text(), "01:00 09:00\n")

    def test_uninstall_retry_resumes_only_failed_package(self):
        self.invoke("pause")
        self.expect("pause")
        failure = self.work / "fail-resume-SynologyPhotos"
        failure.touch()
        self.invoke("uninstall", success=False)
        self.expect("resume")
        self.assertNotIn("--uninstall", self.events.read_text().splitlines())
        self.assertEqual(list(self.state.glob("*.paused")), [self.state / "SynologyPhotos.paused"])
        self.assertTrue(self.script.exists())
        self.assertTrue(self.dsm_clock.exists())
        failure.unlink()
        self.invoke("uninstall")
        self.expect("resume", ["SynologyPhotos"])
        self.assertFalse(self.script.exists())
        self.assertFalse(self.dsm_clock.exists())

    def test_failed_task_removal_keeps_script_for_retry(self):
        self.invoke("pause")
        self.expect("pause")
        failure = self.work / "fail-uninstall"
        failure.touch()
        self.invoke("uninstall", success=False)
        self.expect("resume")
        self.assertEqual(self.events.read_text().splitlines()[-1], "--uninstall")
        self.assertFalse(any(self.state.glob("*.paused")))
        self.assertTrue(self.script.exists())
        self.assertTrue(self.dsm_clock.exists())
        failure.unlink()
        self.invoke("uninstall")
        self.expect()
        self.assertFalse(self.script.exists())
        self.assertFalse(self.dsm_clock.exists())

    def test_uninstall_refuses_a_copy_or_extra_arguments(self):
        self.invoke("pause")
        self.expect("pause")
        other = self.work / "copy.sh"
        original = self.script.read_bytes()
        other.write_bytes(original)
        other.chmod(0o700)
        self.invoke("uninstall", success=False, script=other)
        self.invoke("uninstall", "extra", success=False)
        self.expect()
        self.assertEqual(self.script.read_bytes(), original)
        self.assertEqual(other.read_bytes(), original)
        self.assertTrue(self.dsm_clock.exists())
        self.assertCountEqual([p.stem for p in self.state.glob("*.paused")], PACKAGES)

    def test_uninstall_obeys_both_locks(self):
        self.invoke("pause")
        self.expect("pause")
        for flag, events in (("install-busy", ["lock 8"]), ("busy", ["lock 8", "lock 9"])):
            with self.subTest(flag=flag):
                busy = self.work / flag
                busy.touch()
                self.invoke("uninstall", success=False)
                self.assertEqual(self.events.read_text().splitlines(), events)
                self.expect()
                self.assertTrue(self.script.exists())
                self.assertTrue(self.dsm_clock.exists())
                busy.unlink()

    def test_direct_dsm_edits_take_effect_on_next_invocation(self):
        self.invoke("hours", "23:15", "08:55")
        self.assertFalse((self.config.parent / "hours.txt").exists())
        self.sync_log.unlink()
        self.dsm_clock.write_text("02:30 07:45\n")
        for query in ("hours", "status"):
            output = self.invoke(query, at="13:30")
            self.assertIn("02:30", output)
            self.assertIn("07:45", output)
        self.assertNotIn("would pause", self.invoke("preview", "02:29"))
        self.invoke("apply", at="02:29")
        self.expect()
        self.invoke("apply", at="02:30")
        self.expect("pause")
        self.assertIn("would resume", self.invoke("preview", "07:45"))
        self.invoke("apply", at="07:45")
        self.expect("resume")
        self.assertFalse(self.sync_log.exists())

    def test_hours_cli_rejects_bad_times_before_sync(self):
        for args in (("02:00",), ("02:00", "03:00", "extra"), ("01:00", "01:00"),
                     ("24:00", "08:00"), ("01:00", "08:60"), ("2:00", "09:00"),
                     ("", "09:00"), ("03:30", "09:00 ")):
            with self.subTest(args=args):
                self.invoke("hours", *args, success=False)
        self.assertEqual(self.dsm_clock.read_text(), "01:00 09:00\n")
        self.assertFalse(self.sync_log.exists())
        self.expect()

    def test_menu_rejects_bad_times_without_changing_saved_hours(self):
        self.invoke("hours", "23:15", "08:55")
        self.sync_log.unlink()
        for start, end in (("03:45", "03:45"), ("25:00", "09:00"), ("01:00", "07:60")):
            with self.subTest(start=start, end=end):
                self.invoke("menu", stdin=f"t\n{start}\n{end}\ns\n")
                self.assertEqual(self.dsm_clock.read_text(), "23:15 08:55\n")
        self.assertFalse(self.sync_log.exists())
        self.expect()

    def test_menu_keeps_blank_time_fields(self):
        self.invoke("hours", "23:15", "08:55")
        self.invoke("menu", stdin="t\n\n07:45\ns\n")
        self.assertEqual(self.dsm_clock.read_text(), "23:15 07:45\n")
        self.invoke("menu", stdin="t\n00:30\n\ns\n")
        self.assertEqual(self.dsm_clock.read_text(), "00:30 07:45\n")
        self.assertEqual([line.split()[:4] for line in self.sync_log.read_text().splitlines()], [
            ["01:00", "09:00", "23:15", "08:55"],
            ["23:15", "08:55", "23:15", "07:45"],
            ["23:15", "07:45", "00:30", "07:45"],
        ])
        self.expect()

    def test_menu_saves_packages_and_hours_in_one_sync(self):
        self.invoke("menu", stdin="1\nt\n23:15\n08:55\n3\ns\n")
        self.assertEqual(self.sync_log.read_text(), "01:00 09:00 23:15 08:55 yes\n")
        self.assertEqual(set(self.config.parent.iterdir()), {self.config})
        self.assertEqual(self.dsm_clock.read_text(), "23:15 08:55\n")
        self.assertCountEqual(self.invoke("list").splitlines(), [p for p in INSTALLED if p != "CloudSync"])
        self.expect()

    def test_scheduler_failure_preserves_dsm_hours_and_packages(self):
        self.invoke("remove", "CloudSync")
        self.invoke("hours", "23:15", "08:55")
        before = self.config.read_bytes(), self.dsm_clock.read_bytes()
        self.sync_log.unlink()
        (self.work / "fail-sync").touch()
        self.invoke("menu", stdin="1\nt\n02:05\n07:30\ns\n", success=False)
        self.assertEqual(self.sync_log.read_text(), "23:15 08:55 02:05 07:30 yes\n")
        self.assertEqual((self.config.read_bytes(), self.dsm_clock.read_bytes()), before)
        self.assertEqual(set(self.config.parent.iterdir()), {self.config})
        self.expect()

    def test_restore_works_with_malformed_hours(self):
        self.invoke("hours", "23:15", "08:55")
        self.invoke("apply", at="00:30")
        self.expect("pause")
        self.dsm_clock.write_text("invalid times\n")
        self.invoke("apply", success=False)
        self.expect()
        self.invoke("restore")
        self.expect("resume")

    def test_cannot_move_window_past_paused_services(self):
        self.invoke("apply", at="03:10")
        self.expect("pause")
        self.invoke("hours", "04:00", "10:00", at="03:10", success=False)
        self.assertFalse(self.sync_log.exists())
        self.assertEqual(self.dsm_clock.read_text(), "01:00 09:00\n")
        self.expect()
        self.invoke("restore")
        self.expect("resume")
        self.invoke("hours", "04:00", "10:00", at="03:10")
        self.assertEqual(self.dsm_clock.read_text(), "04:00 10:00\n")
        self.expect()

    def test_status_shows_hours_and_selected_packages(self):
        output = self.invoke("status")
        self.assertIn("01:00", output)
        self.assertIn("09:00", output)
        for package in PACKAGES:
            self.assertIn(package, output)
        self.assertNotIn("paused by Oyasumi", output)
        self.assertFalse(self.state.exists())
        self.assertFalse(self.config.parent.exists())
        self.expect()

    def test_status_tracks_removed_packages_until_restore(self):
        self.invoke("apply")
        self.expect("pause")
        self.invoke("remove", "CloudSync")
        self.assertNotIn("CloudSync", self.invoke("list").splitlines())
        output = self.invoke("status")
        self.assertIn("CloudSync", output)
        self.assertEqual(output.count("paused by Oyasumi"), len(PACKAGES))
        self.expect()
        self.invoke("restore")
        self.expect("resume")
        self.assertNotIn("paused by Oyasumi", self.invoke("status"))

    def test_add_and_remove_are_idempotent_and_affect_only_future_runs(self):
        for _ in range(2):
            self.invoke("add", "MediaServer", "MediaServer", "CloudSync")
            self.assertCountEqual(self.invoke("list").splitlines(), INSTALLED)
            self.assertCountEqual(self.config.read_text().splitlines(), INSTALLED)
        for _ in range(2):
            self.invoke("remove", "PlexMediaServer", "CloudSync", "CloudSync")
        selected = ["DownloadStation", "SynologyPhotos", "MediaServer"]
        self.assertCountEqual(self.invoke("list").splitlines(), selected)
        self.expect_inventory()
        self.expect()
        self.invoke("apply")
        self.expect("pause", selected)

    def test_empty_config_means_no_packages(self):
        self.invoke("remove", *PACKAGES)
        self.assertEqual(self.config.read_text(), "")
        self.assertEqual(self.invoke("list"), "")
        self.invoke("apply")
        self.expect()
        self.invoke("add", "MediaServer")
        self.assertEqual(self.invoke("list").splitlines(), ["MediaServer"])
        self.invoke("apply")
        self.expect("pause", ["MediaServer"])

    def test_reject_invalid_package_arguments(self):
        for cmd in ("list", "available", "status", "menu"):
            self.invoke(cmd, "extra", success=False)
        for args in (("add",), ("remove",)):
            self.invoke(*args, success=False)
        for bad in ("", "Media Server", " CloudSync", "CloudSync ", "../pkg", "-a", "a\nb"):
            for command in ("add", "remove"):
                with self.subTest(command=command, package=bad):
                    self.invoke(command, bad, success=False)
        self.assertCountEqual(self.invoke("list").splitlines(), PACKAGES)
        self.expect()

    def test_failed_bulk_edit_preserves_existing_config(self):
        self.invoke("remove", "CloudSync")
        before = self.config.read_bytes()
        self.invoke("add", "MediaServer", "NotInstalled", success=False)
        self.assertEqual(self.config.read_bytes(), before)
        self.invoke("remove", "DownloadStation", "Bad ID", success=False)
        self.assertEqual(self.config.read_bytes(), before)
        self.expect()

    def test_non_stoppable_or_non_startable_package_is_rejected(self):
        info = self.packages / "MediaServer" / "INFO"
        original = info.read_text()
        for key in ("ctl_stop", "startable"):
            with self.subTest(key=key):
                info.write_text(original + f'{key}="no"\n')
                self.invoke("add", "MediaServer", success=False)
                self.assertCountEqual(self.invoke("list").splitlines(), PACKAGES)
        self.expect()

    def test_package_without_loaded_unit_is_rejected(self):
        self.service("MediaServer", "inactive", enabled="", load="not-found")
        self.invoke("add", "MediaServer", success=False)
        self.assertCountEqual(self.invoke("list").splitlines(), PACKAGES)
        self.expect()

    def test_dependents_or_failed_dependency_check_prevent_add(self):
        dependents = self.work / "dependents-MediaServer"
        dependents.write_text("AnotherPackage\n")
        self.invoke("add", "MediaServer", success=False)
        dependents.unlink()
        (self.work / "fail-list-MediaServer").touch()
        self.invoke("add", "MediaServer", success=False)
        self.assertCountEqual(self.invoke("list").splitlines(), PACKAGES)
        self.expect()

    def test_removed_while_paused_is_still_restored(self):
        for command in ("restore", "apply"):
            with self.subTest(command=command):
                self.invoke("add", "MediaServer")
                self.invoke("apply")
                self.expect("pause", INSTALLED)
                self.invoke("remove", "MediaServer")
                self.expect()
                self.invoke(command, at="09:00")
                self.expect("resume", INSTALLED)

    def test_malformed_config_cannot_execute_commands_or_block_recovery(self):
        self.invoke("add", "MediaServer")
        self.invoke("apply")
        self.expect("pause", INSTALLED)
        self.config.write_text("DownloadStation\n$(touch unexpected)\n")
        self.invoke("apply", success=False)
        self.expect()
        self.invoke("restore")
        self.expect("resume", INSTALLED)
        self.assertFalse((self.work / "unexpected").exists())

    def test_remove_all_during_pause_and_restore_with_broken_config(self):
        self.invoke("apply")
        self.expect("pause")
        self.invoke("menu", stdin="1\n2\n4\n5\ns\n")
        self.assertEqual(self.invoke("list"), "")
        self.assertEqual(self.invoke("status").count("pending restore"), len(PACKAGES))
        self.config.write_text("invalid ID\n")
        self.invoke("apply", at="09:00")
        self.expect("resume")
        self.assertFalse(any(self.state.glob("*.paused")))

    def test_dependency_added_after_selection_is_checked_at_bedtime(self):
        self.invoke("add", "MediaServer")
        (self.work / "dependents-MediaServer").write_text("AnotherPackage\n")
        self.invoke("apply", success=False)
        self.expect("pause")
        self.invoke("restore")
        self.expect("resume")

    def test_menu_hides_unselected_blocked_packages(self):
        (self.work / "dependents-MediaServer").write_text("AnotherPackage\n")
        self.assertNotIn("MediaServer ", self.invoke("menu", stdin="q\n").replace("PlexMediaServer", ""))
        self.assertIn("required by AnotherPackage", self.invoke("available"))
        self.expect()

    def test_invalid_marker_does_not_prevent_other_restores(self):
        self.invoke("apply")
        self.expect("pause")
        (self.state / "bad id.paused").touch()
        self.invoke("restore", success=False)
        self.expect("resume")

    def test_symlink_config_is_rejected(self):
        self.invoke("remove", "CloudSync")
        self.config.unlink()
        self.config.symlink_to(self.calls)
        self.invoke("add", "MediaServer", success=False)
        self.invoke("apply", success=False)
        self.expect()

    def test_invalid_times_and_commands_do_nothing(self):
        for args in (("preview", "24:00"), ("preview", "08:60"), ("apply", "01:00"), ("pause", "extra"), ("stop",)):
            self.invoke(*args, success=False)
            self.expect()
            self.assertFalse(self.state.exists())

    def test_boundaries_and_repeat_runs(self):
        self.invoke("apply", at="00:59")
        self.expect()
        self.invoke("apply", at="01:00")
        self.expect("pause")
        self.invoke("apply", at="08:59")
        self.expect()
        self.invoke("apply", at="09:00")
        self.expect("resume")
        self.invoke("apply", at="09:01")
        self.expect()

    def test_busy_lock_prevents_any_change(self):
        busy = self.work / "busy"
        busy.touch()
        self.invoke("apply", success=False)
        self.expect()
        busy.unlink()
        self.invoke("apply")
        self.expect("pause")
        busy.touch()
        self.invoke("restore", success=False)
        self.expect()
        busy.unlink()
        self.invoke("restore")
        self.expect("resume")

    def test_window_across_midnight(self):
        self.invoke("hours", "23:15", "08:55")
        for query in ("hours", "status"):
            output = self.invoke(query, at="13:30")
            self.assertIn("23:15", output)
            self.assertIn("08:55", output)
        self.assertIn("would pause", self.invoke("preview", "23:15"))
        self.invoke("apply", at="23:14")
        self.expect()
        self.invoke("apply", at="23:15")
        self.expect("pause")
        self.invoke("apply", at="00:00")
        self.invoke("apply", at="08:54")
        self.assertIn("would resume", self.invoke("preview", "08:55"))
        self.expect()
        self.invoke("apply", at="08:55")
        self.expect("resume")
        self.assertEqual(self.sync_log.read_text(), "01:00 09:00 23:15 08:55 no\n")

    def test_missing_package_is_skipped(self):
        self.service("PlexMediaServer", "inactive", enabled="", load="not-found")
        installed = [p for p in PACKAGES if p != "PlexMediaServer"]
        self.invoke("apply")
        self.expect("pause", installed)
        self.invoke("restore")
        self.expect("resume", installed)

    def test_uninstalled_package_loses_its_marker(self):
        self.invoke("apply")
        self.expect("pause")
        self.service("CloudSync", "inactive", enabled="", load="not-found")
        self.invoke("restore")
        self.expect("resume", PACKAGES[:-1])
        self.service("CloudSync", "inactive")
        self.invoke("restore")
        self.expect()

    def test_unsafe_state_directory_is_rejected(self):
        self.state.mkdir()
        self.state.chmod(0o777)
        self.invoke("apply", success=False)
        self.expect()
        self.assertFalse((self.state / "lock").exists())
        self.state.rmdir()
        self.state.symlink_to(self.work, target_is_directory=True)
        self.invoke("apply", success=False)
        self.expect()
        self.assertFalse((self.work / "lock").exists())

    def test_failed_pause_does_not_claim_package(self):
        (self.work / "fail-pause-SynologyPhotos").touch()
        self.invoke("apply", success=False)
        self.expect("pause")
        # A later manual stop must not turn a failed pause into an automatic start.
        self.service("SynologyPhotos", "inactive")
        self.invoke("restore")
        self.expect("resume", [p for p in PACKAGES if p != "SynologyPhotos"])

    def test_only_restore_previously_active_services(self):
        self.service("PlexMediaServer", "inactive")
        self.service("CloudSync", "inactive", "disabled")
        self.invoke("apply")
        self.expect("pause", PACKAGES[:2])
        self.invoke("restore")
        self.expect("resume", PACKAGES[:2])
        self.invoke("restore")
        self.expect()

    def test_manually_disabled_service_stays_disabled(self):
        self.invoke("apply")
        self.expect("pause")
        self.service("CloudSync", "inactive", "disabled")
        self.invoke("apply", at="09:00")
        self.expect("resume", PACKAGES[:-1])

    def test_failed_resume_can_be_retried(self):
        self.invoke("apply")
        self.expect("pause")
        failure = self.work / "fail-resume-SynologyPhotos"
        failure.touch()
        self.invoke("apply", at="09:00", success=False)
        self.expect("resume")
        failure.unlink()
        self.invoke("apply", at="09:05")
        self.expect("resume", ["SynologyPhotos"])
        self.invoke("restore")
        self.expect()

    def test_unconfirmed_activation_does_not_block_other_packages(self):
        self.invoke("apply")
        self.expect("pause")
        stuck = self.work / "stuck-SynologyPhotos"
        stuck.touch()
        self.invoke("restore", success=False)
        self.expect("resume")
        stuck.unlink()
        self.service("SynologyPhotos", "inactive")
        self.invoke("restore")
        self.expect("resume", ["SynologyPhotos"])


if __name__ == "__main__":
    unittest.main()
