"""Processes that race for one instance or one file, again and again: exactly one of them gets it."""
import json
import subprocess
import sys
import tarfile
import unittest

from integration import harness

RACK = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/ansible/plugins/module_utils")
from labrack import Failure, instance, outside
for line in sys.stdin:
    if line == "read\\n":
        inst = instance.Instance("mailpit", "default", Path(sys.argv[1]), outside.real())
        print("ready", flush=True)
    elif line == "begin\\n":
        try:
            inst.begin("remove", "applying", purge=True)
            print(inst.operation["id"], flush=True)
        except Failure as error:
            print("refused" if "another rack" in str(error) else error, flush=True)
    else:
        inst.finish()
        print("done", flush=True)
"""


class Races(unittest.TestCase):
    def setUp(self):
        self.guest = harness.Guest()
        self.addCleanup(self.guest.close)

    def test_eight_processes_begin_at_once(self):
        self.guest.settings()
        racks = [subprocess.Popen([sys.executable, "-B", "-c", RACK, self.guest.engine], text=True, env=self.guest.env,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE) for _ in range(8)]
        for rack in racks:
            self.addCleanup(rack.communicate)

        def tell(who, line):
            for rack in who:
                rack.stdin.write(line + "\n")
                rack.stdin.flush()
            return [rack.stdout.readline().strip() for rack in who]
        for _ in range(20):
            self.assertEqual(set(tell(racks, "read")), {"ready"})
            answers = tell(racks, "begin")
            [winner] = [i for i, answer in enumerate(answers) if answer != "refused"]
            self.assertEqual(self.guest.operation()["id"], answers[winner])
            self.assertEqual(tell([racks[winner]], "finish"), ["done"])
        self.assertEqual(sorted(path.name for path in self.guest.dir().iterdir()), ["settings.yml", "state.json"])

    def test_two_backups_race_for_an_output(self):
        self.guest.publish("v1.0.0")
        for name in ("one", "two"):
            self.guest.settings(name)
            self.assertEqual(self.guest.rack("install", name).returncode, 0)
        output = self.guest.root / "mine.tar.zst"
        for _ in range(3):
            runs = [subprocess.Popen([self.guest.shim, "backup", "--app", "mailpit", "--instance", name, "--output",
                                      output], env=self.guest.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     text=True) for name in ("one", "two")]
            outputs = [run.communicate()[0] for run in runs]
            self.assertEqual(sorted(run.returncode for run in runs), [0, 1], outputs)
            winner = [run.returncode for run in runs].index(0)
            self.assertIn("exists already", outputs[1 - winner])
            with subprocess.Popen(["zstd", "-dcq", output], stdout=subprocess.PIPE) as zstd, \
                    tarfile.open(fileobj=zstd.stdout, mode="r|") as tar:
                [meta] = [json.load(tar.extractfile(item)) for item in tar if item.name == "bundle.json"]
            self.assertEqual(meta["instance"], ("one", "two")[winner])
            self.assertEqual(list(self.guest.root.glob(".*.part")), [])
            output.unlink()
