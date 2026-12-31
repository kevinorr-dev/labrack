"""Ansible's default output with secrets masked, and a result file for rack-engine."""
import functools
import json
import os
import sys
from pathlib import Path

from ansible.errors import AnsibleError
from ansible.executor.task_executor import TaskContext, TaskExecutor
from ansible.module_utils.secrets import mask_secrets, register_secrets
from ansible.playbook.task import Task
from ansible.plugins.callback.default import CallbackModule as Default

# Ansible gives its module_utils path to modules only.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "module_utils"))
from labrack import Failure, manifest, paths, redact  # noqa: E402

DOCUMENTATION = """
    name: labrack
    type: stdout
    short_description: Ansible's default output, with secrets masked
    description:
      - Registers every value in an instance's C(secrets.yml), and every input of a C(no_log) task, with Ansible's own
        masking, which covers all that is printed or logged. Inputs are its arguments, environment and loop items.
      - Stops the run when a C(secrets.yml) can't be read, because its values could then not be masked.
      - Writes the run's failures and custom stats to the file E(LABRACK_RESULT) names.
    extends_documentation_fragment:
      - default_callback
      - result_format_callback
"""


def is_hidden(task, templar):
    """Whether a task has no_log. One that can't tell yet, such as when it depends on the loop's item, counts as such."""
    try:
        return task.no_log if task.finalized else task.post_validate_attribute("no_log", templar=templar)
    except Exception:
        return True


def learn_inputs():
    """Make Ansible register the inputs of no_log tasks where it evaluates them.

    No callback gets them: loop items exist only in the worker process, and evaluating an expression again can give
    another value. Workers are forked from this process, so they have these wrappers too, and Ansible passes on what a
    worker registers before anything that worker prints.
    """
    if hasattr(Task.post_validate, "__wrapped__"):
        return
    post_validate, get_loop_items = Task.post_validate, TaskExecutor._get_loop_items

    @functools.wraps(post_validate)
    def validated(task, templar):
        hidden = is_hidden(task, templar)
        try:
            return post_validate(task, templar)
        finally:
            if hidden:
                register_secrets(redact.forms([task.args, task.environment]))

    @functools.wraps(get_loop_items)
    def looped(executor):
        items = get_loop_items(executor)
        if items and is_hidden(executor._task, TaskContext.current().task_templar):
            register_secrets(redact.forms(items))
        return items

    Task.post_validate, TaskExecutor._get_loop_items = validated, looped


class CallbackModule(Default):
    CALLBACK_NAME = "labrack"

    def __init__(self):
        super().__init__()
        self.failures, self.seen = [], {}
        learn_inputs()
        try:
            self.learn_secrets()
        except Failure as error:
            raise AnsibleError(f"refusing to run without masking: {error}") from None

    def learn_secrets(self):
        """Register the values of every secrets.yml, including those of a bundle being restored."""
        for pattern in ("*/*/secrets.yml", "*/*/.staging-*/secrets.yml", "*/*/.old-*/secrets.yml"):
            for path in paths.APPS.glob(pattern):
                try:
                    status = path.stat()
                except FileNotFoundError:
                    continue
                version = (status.st_ino, status.st_size, status.st_mtime_ns)
                if self.seen.get(path) != version:
                    register_secrets(redact.forms(manifest.load_yaml(path)))
                    self.seen[path] = version

    def v2_playbook_on_task_start(self, task, is_conditional):
        try:
            self.learn_secrets()
        except Failure as error:
            self.failures.append(f"refusing to go on without masking: {error}")
            self.write_result({})
            sys.stdout.flush()
            os.write(2, f"{self.failures[-1]}\n".encode())
            os._exit(2)  # an exception from a callback is only a warning to Ansible
        super().v2_playbook_on_task_start(task, is_conditional)

    def v2_runner_on_failed(self, result, ignore_errors=False):
        # A loop says only that an item failed; the item says why. The default callback drops the items.
        details = next((item for item in result.result.get("results") or []
                        if item.get("failed") or "exception" in item), result.result)
        super().v2_runner_on_failed(result, ignore_errors)
        if not ignore_errors:
            text = details.get("msg") or details.get("censored") or "failed"
            extra = str(details.get("stderr") or "").strip()
            if extra and extra not in str(text):
                text = f"{text}: {extra}"
            self.failures.append(f"{result.task.get_name().rpartition(' : ')[2]}: {text}")

    def v2_playbook_on_stats(self, stats):
        super().v2_playbook_on_stats(stats)
        self.write_result(stats.custom.get("_run", {}))

    def write_result(self, stats):
        if path := os.environ.get("LABRACK_RESULT"):
            failures = [mask_secrets(line) for line in self.failures]
            with open(path, "w") as file:
                json.dump({"stats": stats, "failures": failures}, file, default=str)
