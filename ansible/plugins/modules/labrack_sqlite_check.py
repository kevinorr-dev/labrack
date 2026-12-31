#!/usr/bin/python
"""Fail unless a file, when it exists, is an intact SQLite database."""
import os
import sqlite3

from ansible.module_utils.basic import AnsibleModule


def main():
    module = AnsibleModule({"path": {"type": "str", "required": True}}, supports_check_mode=True)
    path = module.params["path"]
    if not os.path.exists(path):
        module.exit_json(changed=False)
    try:
        database = sqlite3.connect(path)
        try:
            answer = database.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            database.close()
    except sqlite3.Error as error:
        answer = str(error)
    if answer != "ok":
        module.fail_json(msg=f"{os.path.basename(path)} is not an intact SQLite database: {answer}")
    module.exit_json(changed=False)


if __name__ == "__main__":
    main()
