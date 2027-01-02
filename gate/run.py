#!/usr/bin/env python3
"""Run the gate's tests by tier, and hold each tier to its rule.

    run.py                    every unit and integration test, and the proofs that gate/proofs/active lists
    run.py FILE... [-k NAME]  only these files, and in them only the tests whose name contains NAME

Unit files share one process, in which starting a program or using the network fails the run, even when the code under
test catches the error. Every other file gets a process of its own. No test sees the private lab's variables.
Standard input is empty, so a test that asks a question can't wait for an answer in a terminal.
"""
import argparse
import importlib.util
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

GATE = Path(__file__).resolve().parent
PRIVATE = ("LABRACK_LAB_DIR", "LABRACK_WORK_DIR", "LABRACK_REDACT_FILE")
OUTSIDE = {"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.fork", "os.forkpty", "pty.spawn",
           "socket.connect", "socket.bind", "socket.sendto", "socket.sendmsg", "socket.getaddrinfo",
           "socket.gethostbyname", "socket.gethostbyaddr"}


def plan(found, active):
    """Which files run, from the test files found and the lines of `active`, all relative to gate/.

    Returns (unit files, other files, what is wrong).
    """
    tiers, wrong = {"unit": [], "integration": [], "proofs": []}, []
    for name in sorted(found):
        tier = name.split("/")[0]
        if tier not in tiers or "/" not in name:
            wrong.append(f"gate/{name}: a test belongs in gate/unit/, gate/integration/ or gate/proofs/")
        else:
            tiers[tier].append(name)
    listed = [line.strip() for line in active if line.strip() and not line.strip().startswith("#")]
    for name in listed:
        if name not in tiers["proofs"]:
            wrong.append(f"gate/proofs/active: {name} is not a proof, such as proofs/issue-12/test-name.py")
    return tiers["unit"], tiers["integration"] + list(dict.fromkeys(listed)), wrong


class Result(unittest.TextTestResult):
    current = "loading the tests"

    def startTest(self, test):
        Result.current = test.id()
        super().startTest(test)


def forbid_outside():
    """Fail this process's tests when they reach outside it. Returns the list that collects each attempt."""
    attempts = []

    def hook(event, _):
        if event in OUTSIDE:
            attempts.append(f"{Result.current}: {event}")
            raise RuntimeError(f"a unit test can't use {event}: pass in a fake, or test it in gate/integration/")
    sys.addaudithook(hook)
    return attempts


def run_here(files, pattern, guarded):
    """Run these files' tests in this process. Returns whether they passed."""
    sys.path[:0] = [str(GATE), str(GATE.parent), str(GATE.parent / "ansible/plugins/module_utils")]
    attempts = forbid_outside() if guarded else []
    loader, suite = unittest.TestLoader(), unittest.TestSuite()
    if pattern:
        loader.testNamePatterns = [f"*{pattern}*"]
    for number, path in enumerate(files):
        spec = importlib.util.spec_from_file_location(f"{Path(path).stem.replace('-', '_')}_{number}", path)
        module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        suite.addTests(loader.loadTestsFromModule(module))
    if not suite.countTestCases():
        print("no tests found", file=sys.stderr)
        return False
    result = unittest.TextTestRunner(resultclass=Result, durations=5).run(suite)
    for attempt in attempts:
        print(f"FAIL: reached outside the process in {attempt}", file=sys.stderr)
    return result.wasSuccessful() and not attempts


def run_apart(title, files, pattern, guarded=False):
    """Run these files in one new process. Returns whether they passed."""
    print(f"== {title}", flush=True)
    command = [sys.executable, "-B", __file__, "--here", *(["--guarded"] if guarded else []),
               *(["-k", pattern] if pattern else []), *map(str, files)]
    env = {name: value for name, value in os.environ.items() if name not in PRIVATE}
    started = time.monotonic()
    passed = subprocess.run(command, env=env, stdin=subprocess.DEVNULL).returncode == 0
    print(f"-- {title}: {'passed' if passed else 'FAILED'} in {time.monotonic() - started:.1f}s", flush=True)
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("files", nargs="*", type=Path, metavar="FILE")
    parser.add_argument("-k", dest="pattern", metavar="NAME")
    parser.add_argument("--here", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--guarded", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.here:
        sys.exit(not run_here(args.files, args.pattern, args.guarded))

    active = GATE / "proofs/active"
    found = [path.relative_to(GATE).as_posix() for path in GATE.rglob("test-*.py")]
    unit, others, wrong = plan(found, active.read_text().splitlines())
    if args.files:
        chosen = []
        for path in args.files:
            path = path.resolve()
            name = path.relative_to(GATE).as_posix() if path.is_relative_to(GATE) else str(path)
            if name not in found:
                wrong.append(f"{name}: not a test-*.py file in gate/")
            chosen.append(name)
        unit = [name for name in chosen if name.startswith("unit/")]
        others = [name for name in chosen if not name.startswith("unit/")]
    if wrong:
        sys.exit("\n".join(wrong))
    passed = [run_apart("unit", [GATE / name for name in unit], args.pattern, guarded=True)] if unit else []
    passed += [run_apart(name, [GATE / name], args.pattern) for name in others]
    if not passed:
        sys.exit("no tests found")
    sys.exit(not all(passed))


if __name__ == "__main__":
    main()
