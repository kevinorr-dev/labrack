#!/usr/bin/python
"""Copy a live SQLite database consistently, with SQLite's own online backup."""
import os
import shutil
import sqlite3

from ansible.module_utils.basic import AnsibleModule


def main():
    module = AnsibleModule({"src": {"type": "str", "required": True}, "dest": {"type": "str", "required": True}})
    src, dest = module.params["src"], module.params["dest"]
    if not os.path.exists(src):
        module.exit_json(changed=False, saved=False)
    try:
        os.makedirs(os.path.dirname(dest), 0o700, exist_ok=True)
        live = sqlite3.connect(src, timeout=60)
        copy = sqlite3.connect(dest)
        try:
            live.backup(copy)
        finally:
            copy.close()
            live.close()
        status = os.stat(src)
        shutil.copystat(src, dest)
        if os.geteuid() == 0:
            os.chown(dest, status.st_uid, status.st_gid)
    except (OSError, sqlite3.Error) as error:
        module.fail_json(msg=f"can't snapshot {src}: {error}")
    module.exit_json(changed=True, saved=True)


if __name__ == "__main__":
    main()
