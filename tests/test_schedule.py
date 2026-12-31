"""Run the embedded schedule synchronizer against a private DSM fixture."""

import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "oyasumi.sh"
PAUSE = "/bin/bash /usr/local/sbin/oyasumi.sh pause"
RESTORE = "/bin/bash /usr/local/sbin/oyasumi.sh restore"
START = "Oyasumi Synology - Start"
END = "Oyasumi Synology - End"

# Simulate DSM updating both the task and cron before reporting an API error.
API = r'''#!/usr/bin/env python3
import base64, json, sys
from pathlib import Path

root = Path(__file__).parent
cron = root / "crontab"
lines = cron.read_text().splitlines()
if Path(__file__).name == "synoschedtask":
    assert len(sys.argv) == 3 and sys.argv[1] == "--del" and sys.argv[2].startswith("id=")
    tid = sys.argv[2][3:]
    assert tid.isdigit()
    with (root / "calls").open("a") as log:
        print(tid, "delete", file=log)
    if (root / ("reject-delete-" + tid)).exists():
        sys.exit(1)
    (root / "tasks" / (tid + ".task")).unlink()
    if (root / ("keep-cron-" + tid)).exists():
        sys.exit(0)  # DSM reported success while the cron entry is still live.
    cron.write_text("".join(line + "\n" for line in lines if not line.endswith(" --run id=" + tid)))
    sys.exit(0)

assert sys.argv[1] == "--exec"
args = dict(arg.split("=", 1) for arg in sys.argv[2:])
assert args["api"] == "SYNO.Core.TaskScheduler.Root" and args["method"] in ("set", "create")
assert args["version"] == "4" and args["real_owner"] == args["owner"] == "root"
assert args["enable"] == "true"
schedule = json.loads(args["schedule"])
extra = json.loads(args["extra"])
hour, minute = int(schedule["hour"]), int(schedule["minute"])
assert int(schedule["last_work_hour"]) == hour
create = args["method"] == "create"
if create:
    assert args["type"] == "script" and "id" not in args
    tid = next(i for i in ("83", "47", "122") if not (root / "tasks" / (i + ".task")).exists())
else:
    tid = args["id"]
task = root / "tasks" / (tid + ".task")
with (root / "calls").open("a") as log:
    if create:
        print(tid, "create", hour, minute, file=log)
    else:
        print(tid, hour, minute, file=log)
print(json.dumps({"request": args}))
fail_start = create and args["name"] == "Oyasumi Synology - Start"
if fail_start and (root / "fail-before").exists():
    print(json.dumps({"success": False, "error": {"code": 105}}))
    sys.exit(0)
if create:
    assert schedule["week_day"] == "0,1,2,3,4,5,6" and int(schedule["repeat_date"]) == 1001
    data = {"id": tid, "name": args["name"], "owner": 0, "state": "enabled",
            "type": "daily", "week": "1111111", "app": "SYNO.SDS.TaskScheduler.Script",
            "cmdArgv": "", "repeat min": schedule["repeat_min"], "repeat hour": schedule["repeat_hour"],
            "repeat min store config": json.dumps(schedule["repeat_min_store_config"]),
            "repeat hour store config": json.dumps(schedule["repeat_hour_store_config"])}
    lines.append(f"{minute} {hour} * * * root /usr/syno/bin/synoschedtask --run id={tid}")
else:
    data = dict(line.split("=", 1) for line in task.read_text().splitlines())
    assert args["name"] == data["name"]
data.update({"run hour": hour, "run min": minute, "last work hour": hour,
             "app args": json.dumps(extra, sort_keys=True),
             "cmd": base64.b64encode(extra["script"].encode()).decode()})
task.write_text("".join(f"{key}={value}\n" for key, value in data.items()))
for i, line in enumerate(lines):
    if line.endswith(" --run id=" + tid):
        lines[i] = f"{minute} {hour} " + line.split(None, 2)[2]
cron.write_text("\n".join(lines) + "\n")
if (root / "discard-staged").exists() and (hour, minute) == (8, 55):
    # Lose the staged package list between the last DSM write and os.replace.
    (root / "config" / ".packages.abcdef").unlink()
if (fail_start and (root / "fail-after").exists()) or ((root / "fail").exists() and (hour, minute) == (8, 55)):
    print(json.dumps({"success": False, "error": {"code": 105}}))
elif create:
    print(json.dumps({"success": True, "data": {"id": int(tid)}}))
else:
    print(json.dumps({"success": True}))
'''


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=SOURCE.parent / "tests")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tasks = self.root / "tasks"
        self.tasks.mkdir()
        self.cron = self.root / "crontab"
        self.api = self.root / "synowebapi"
        self.scheduler = self.root / "synoschedtask"
        for stub in (self.api, self.scheduler):
            stub.write_text(API)
            stub.chmod(0o700)
        self.calls = self.root / "calls"
        self.calls.touch()
        self.config = self.root / "config"
        self.config.mkdir()
        self.packages = self.config / "packages.txt"
        self.packages.write_text("CloudSync\n")
        self.staged = self.config / ".packages.abcdef"
        self.staged.write_text("DownloadStation\n")
        self.script = self.root / "sync.py"
        code = SOURCE.read_text().split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        for original, private in (
            ("/usr/syno/etc/synoschedule.d/root", self.tasks),
            ("/etc/crontab", self.cron),
            ("/usr/syno/bin/synowebapi", self.api),
        ):
            self.assertIn(original, code)
            code = code.replace(original, str(private))
            self.assertNotIn(original, code)
        # Leave the literal in cron_matches alone. Only replace the executable.
        assignment = 'SCHEDTASK = "/usr/syno/bin/synoschedtask"'
        self.assertEqual(code.count(assignment), 1)
        code = code.replace(assignment, f"SCHEDTASK = {str(self.scheduler)!r}")
        self.script.write_text(code)
        self.add_task(10, START, 1, PAUSE)
        self.add_task(9, END, 9, RESTORE)
        self.add_task(19, "Unrelated task", 9, "/bin/true")
        self.foreign = self.task(19).read_bytes()

    def task(self, tid):
        return self.tasks / f"{tid}.task"

    @staticmethod
    def cron_line(tid, hour, minute=0):
        return f"{minute} {hour} * * * root /usr/syno/bin/synoschedtask --run id={tid}\n"

    def add_task(self, tid, name, hour, command):
        extra = dict(notify_enable=True, notify_mail=f"task{tid}@example.org",
                     notify_if_error=bool(tid % 2), script=command)
        self.task(tid).write_text(
            f"id={tid}\nlast work hour={hour}\ntype=daily\nweek=1111111\nname={name}\nowner=0\n"
            "repeat min store config=[]\nrepeat hour store config=["
            + ",".join(map(str, range(1, 24))) + "]\nrepeat hour=0\n"
            f"app args={json.dumps(extra, sort_keys=True)}\nstate=enabled\n"
            f"cmd={base64.b64encode(command.encode()).decode()}\nrun hour={hour}\nrun min=0\n"
            "app=SYNO.SDS.TaskScheduler.Script\nrepeat min=0\ncmdArgv=\n"
        )
        with self.cron.open("a") as cron:
            cron.write(self.cron_line(tid, hour))

    def fields(self, tid):
        return dict(line.split("=", 1) for line in self.task(tid).read_text().splitlines())

    def sync(self, *args, success=True):
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(self.script), *args],
            cwd=self.root, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.assertFalse((self.config / "hours.txt").exists())
        self.assertEqual(self.task(19).read_bytes(), self.foreign)
        self.assertIn(self.cron_line(19, 9), self.cron.read_text())
        self.assertNotIn("19", [line.split()[0] for line in self.calls.read_text().splitlines()])
        return result.stdout

    def invoke(self, success, staged=True):
        self.sync(str(self.config), "01:00", "09:00", "23:15", "08:55",
                  str(self.staged) if staged else "", success=success)
        self.assertEqual(self.packages.read_text(), "DownloadStation\n" if staged and success else "CloudSync\n")

    def check_time(self, tid, hour, minute):
        fields = self.fields(tid)
        self.assertEqual([fields[k] for k in ("run hour", "run min", "last work hour")],
                         [str(hour), str(minute), str(hour)])
        self.assertIn(self.cron_line(tid, hour, minute), self.cron.read_text())

    def edit_end_in_dsm(self):
        end = self.task(9)
        end.write_text(end.read_text().replace("hour=9\n", "hour=8\n")
                       .replace("run min=0\n", "run min=4\n"))
        self.cron.write_text(self.cron.read_text().replace(self.cron_line(9, 9), self.cron_line(9, 8, 4)))

    def remove_tasks(self, *ids):
        for tid in ids:
            self.task(tid).unlink()
        suffixes = tuple(f" --run id={tid}\n" for tid in ids)
        lines = self.cron.read_text().splitlines(keepends=True)
        self.cron.write_text("".join(line for line in lines if not line.endswith(suffixes)))

    def scheduler_state(self):
        return self.cron.read_bytes(), {p.name: p.read_bytes() for p in self.tasks.glob("*.task")}

    def test_setup_creates_restore_first_and_is_idempotent(self):
        self.remove_tasks(9, 10)
        self.sync("--setup")
        self.assertEqual(self.calls.read_text().splitlines(), ["83 create 9 0", "47 create 1 0"])
        for tid, name, command in ((83, END, RESTORE), (47, START, PAUSE)):
            fields = self.fields(tid)
            self.assertEqual(fields["name"], name)
            self.assertEqual(json.loads(fields["app args"])["script"], command)
            self.assertEqual(base64.b64decode(fields["cmd"]).decode(), command)
        self.assertEqual(self.sync(), "01:00 09:00\n")
        installed = self.scheduler_state()
        self.calls.write_text("")
        self.sync("--setup")
        self.assertEqual(self.calls.read_text(), "")
        self.assertEqual(self.scheduler_state(), installed)

    def test_setup_preserves_custom_hours_and_notifications(self):
        self.edit_end_in_dsm()
        original = self.scheduler_state()
        self.sync("--setup")
        self.assertEqual(self.calls.read_text(), "")
        self.assertEqual(self.scheduler_state(), original)
        self.remove_tasks(10)
        self.sync("--setup")
        self.assertEqual(self.calls.read_text().splitlines(), ["83 create 1 0"])
        self.assertEqual(self.task(9).read_bytes(), original[1]["9.task"])
        self.assertEqual(self.sync(), "01:00 08:04\n")

    def check_setup_refused(self):
        original = self.scheduler_state()
        self.sync("--setup", success=False)
        self.assertEqual(self.calls.read_text(), "")
        self.assertEqual(self.scheduler_state(), original)

    def test_setup_rejects_foreign_script_with_reserved_name(self):
        self.remove_tasks(9, 10)
        self.add_task(72, START, 1, "/bin/true")
        self.check_setup_refused()

    def test_setup_rejects_disabled_task(self):
        self.remove_tasks(9)
        start = self.task(10)
        start.write_text(start.read_text().replace("state=enabled", "state=disabled"))
        self.check_setup_refused()

    def test_setup_rejects_duplicate_name(self):
        self.add_task(71, END, 7, RESTORE)
        self.check_setup_refused()

    def test_setup_does_not_duplicate_a_renamed_task(self):
        start = self.task(10)
        start.write_text(start.read_text().replace(START, "Renamed in DSM"))
        self.check_setup_refused()

    def test_setup_rejects_default_end_equal_to_custom_start(self):
        self.remove_tasks(9, 10)
        self.add_task(61, START, 9, PAUSE)
        self.check_setup_refused()

    def check_create_failure(self, marker, deleted):
        (self.root / marker).touch()
        original = self.scheduler_state()
        self.sync("--setup", success=False)
        calls = self.calls.read_text().splitlines()
        self.assertEqual(calls[:2], ["83 create 9 0", "47 create 1 0"])
        self.assertCountEqual(calls[2:], deleted)
        self.assertEqual(self.scheduler_state(), original)

    def test_setup_rolls_back_if_start_rejected_before_creation(self):
        self.remove_tasks(9, 10)
        self.check_create_failure("fail-before", ["83 delete"])

    def test_setup_rolls_back_if_start_rejected_after_creation(self):
        self.remove_tasks(9, 10)
        self.check_create_failure("fail-after", ["47 delete", "83 delete"])

    def test_setup_rollback_keeps_existing_end(self):
        self.remove_tasks(10)
        self.edit_end_in_dsm()
        original = self.scheduler_state()
        (self.root / "fail-after").touch()
        self.sync("--setup", success=False)
        self.assertEqual(self.calls.read_text().splitlines(), ["83 create 1 0", "83 delete"])
        self.assertEqual(self.scheduler_state(), original)

    def check_uninstall(self, allowed=True):
        state = self.scheduler_state()
        calls = self.calls.read_bytes()
        self.sync("--check-uninstall", success=allowed)
        self.assertEqual(self.calls.read_bytes(), calls)
        self.assertEqual(self.scheduler_state(), state)
        if not allowed:
            # A direct uninstall must preflight both tasks, even without the separate check.
            self.sync("--uninstall", success=False)
            self.assertEqual(self.calls.read_bytes(), calls)
            self.assertEqual(self.scheduler_state(), state)

    def assert_only_foreign_task(self):
        self.assertEqual(self.scheduler_state(), (self.cron_line(19, 9).encode(), {"19.task": self.foreign}))

    def test_uninstall_uses_actual_ids_and_removes_start_first(self):
        self.remove_tasks(9, 10)
        self.add_task(26, END, 7, RESTORE)
        self.add_task(87, START, 23, PAUSE)
        self.check_uninstall()
        self.sync("--uninstall")
        self.assert_only_foreign_task()
        self.check_uninstall()
        self.sync("--uninstall")
        self.assertEqual(self.calls.read_text().splitlines(), ["87 delete", "26 delete"])
        self.assert_only_foreign_task()

    def test_uninstall_disabled_start_without_cron_or_end(self):
        self.remove_tasks(9)
        start = self.task(10)
        start.write_text(start.read_text().replace("state=enabled", "state=disabled"))
        self.cron.write_text(self.cron.read_text().replace(self.cron_line(10, 1), ""))
        self.check_uninstall()
        self.sync("--uninstall")
        self.assertEqual(self.calls.read_text().splitlines(), ["10 delete"])
        self.assert_only_foreign_task()

    def test_uninstall_rejects_foreign_script_before_any_delete(self):
        self.remove_tasks(9)
        self.add_task(9, END, 9, "/bin/true")
        self.check_uninstall(allowed=False)

    def test_uninstall_rejects_foreign_owner(self):
        end = self.task(9)
        end.write_text(end.read_text().replace("owner=0", "owner=1024"))
        self.check_uninstall(allowed=False)

    def test_uninstall_rejects_duplicate_name(self):
        self.add_task(73, END, 8, RESTORE)
        self.check_uninstall(allowed=False)

    def test_uninstall_rejects_renamed_task(self):
        end = self.task(9)
        end.write_text(end.read_text().replace(END, "Renamed in DSM"))
        self.check_uninstall(allowed=False)

    def test_uninstall_can_retry_rejected_second_delete(self):
        marker = self.root / "reject-delete-9"
        marker.touch()
        end = self.task(9).read_bytes()
        self.sync("--uninstall", success=False)
        self.assertEqual(self.calls.read_text().splitlines(), ["10 delete", "9 delete"])
        self.assertFalse(self.task(10).exists())
        self.assertNotIn(self.cron_line(10, 1), self.cron.read_text())
        self.assertEqual(self.task(9).read_bytes(), end)
        self.assertIn(self.cron_line(9, 9), self.cron.read_text())
        marker.unlink()
        self.check_uninstall()
        self.sync("--uninstall")
        self.assertEqual(self.calls.read_text().splitlines(), ["10 delete", "9 delete", "9 delete"])
        self.assert_only_foreign_task()

    def test_uninstall_stops_before_end_if_start_cron_remains(self):
        (self.root / "keep-cron-10").touch()
        end = self.task(9).read_bytes()
        original = self.cron.read_bytes()
        self.sync("--uninstall", success=False)
        self.assertEqual(self.calls.read_text().splitlines(), ["10 delete"])
        self.assertFalse(self.task(10).exists())
        self.assertEqual(self.cron.read_bytes(), original)
        self.assertEqual(self.task(9).read_bytes(), end)

    def test_uninstall_detects_stale_end_cron(self):
        (self.root / "keep-cron-9").touch()
        self.sync("--uninstall", success=False)
        self.assertEqual(self.calls.read_text().splitlines(), ["10 delete", "9 delete"])
        self.assertFalse(self.task(9).exists())
        self.assertIn(self.cron_line(9, 9), self.cron.read_text())

    def test_read_follows_edits_in_dsm(self):
        self.assertEqual(self.sync(), "01:00 09:00\n")
        self.edit_end_in_dsm()
        self.assertEqual(self.sync(), "01:00 08:04\n")
        self.assertEqual(self.calls.read_text(), "")
        self.assertEqual(self.packages.read_text(), "CloudSync\n")

    def test_stale_original_hours_cannot_overwrite_dsm_edit(self):
        self.edit_end_in_dsm()
        self.invoke(False)
        self.assertEqual(self.calls.read_text(), "")
        self.check_time(10, 1, 0)
        self.check_time(9, 8, 4)

    def test_wait_for_dsm_to_refresh_cron(self):
        original = self.cron.read_text()
        self.edit_end_in_dsm()
        refreshed = self.cron.read_text()
        self.cron.write_text(original)
        timer = threading.Timer(0.35, self.cron.write_text, args=(refreshed,))
        timer.start()
        try:
            self.assertEqual(self.sync(), "01:00 08:04\n")
            self.assertEqual(self.calls.read_text(), "")
        finally:
            timer.join()

    def test_persistent_cron_mismatch_prevents_changes(self):
        self.cron.write_text(self.cron.read_text().replace("id=9\n", "id=92\n"))
        self.invoke(False)
        self.assertEqual(self.calls.read_text(), "")

    def test_schedule_and_notifications(self):
        old = {tid: json.loads(self.fields(tid)["app args"]) for tid in (9, 10)}
        self.invoke(True)
        self.check_time(10, 23, 15)
        self.check_time(9, 8, 55)
        self.assertEqual(self.sync(), "23:15 08:55\n")
        for tid, extra in old.items():
            self.assertEqual(json.loads(self.fields(tid)["app args"]), extra)

    def test_discover_arbitrary_ids_without_package_change(self):
        for old, new in ((10, 58), (9, 37)):
            path = self.task(old)
            self.task(new).write_text(path.read_text().replace(f"id={old}\n", f"id={new}\n"))
            path.unlink()
            self.cron.write_text(self.cron.read_text().replace(f"id={old}\n", f"id={new}\n"))
        self.invoke(True, staged=False)
        self.check_time(58, 23, 15)
        self.check_time(37, 8, 55)

    def test_missing_second_task(self):
        self.task(9).unlink()
        self.sync(success=False)
        self.invoke(False)
        self.assertEqual(self.calls.read_text(), "")

    def test_end_task_must_restore(self):
        task = self.task(9)
        task.write_text(task.read_text().replace(RESTORE, PAUSE).replace(
            base64.b64encode(RESTORE.encode()).decode(), base64.b64encode(PAUSE.encode()).decode()))
        self.sync(success=False)
        self.invoke(False)
        self.assertEqual(self.calls.read_text(), "")

    def test_unsafe_task_rejected_before_first_write(self):
        task = self.task(9)
        original = task.read_text()
        fields = self.fields(9)
        bad_cmd = base64.b64encode(b"/bin/false").decode()
        for key, value in (("state", "disabled"), ("cmd", bad_cmd),
                           ("app args", fields["app args"].replace(RESTORE, "/bin/false"))):
            with self.subTest(key=key):
                task.write_text(original.replace(f"{key}={fields[key]}\n", f"{key}={value}\n"))
                self.invoke(False)
                self.assertEqual(self.calls.read_text(), "")
                task.write_text(original)

    def check_rollback(self, marker):
        (self.root / marker).touch()
        original = self.cron.read_text()
        tasks = [self.fields(tid) for tid in (9, 10)]
        self.invoke(False)
        self.assertEqual(self.calls.read_text().splitlines()[:2], ["10 23 15", "9 8 55"])
        self.assertEqual(self.cron.read_text(), original)
        self.assertEqual([self.fields(tid) for tid in (9, 10)], tasks)

    def test_second_write_fails_after_mutation(self):
        self.check_rollback("fail")

    def test_package_commit_failure_rolls_back_both_tasks(self):
        self.check_rollback("discard-staged")
        self.assertFalse(self.staged.exists())
