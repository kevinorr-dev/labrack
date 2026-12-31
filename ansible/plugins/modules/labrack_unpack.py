#!/usr/bin/python
"""Unpack a bundle into a new 0700 staging directory, refusing anything a backup would not contain."""
import os

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.labrack import Failure, bundle, place


def main():
    module = AnsibleModule({"path": {"type": "str", "required": True}, "dest": {"type": "str", "required": True},
                            "app": {"type": "str", "required": True}, "sha256": {"type": "str"}})
    path, dest = module.params["path"], module.params["dest"]
    try:
        if module.params["sha256"] and bundle.digest(path) != module.params["sha256"]:
            raise Failure(f"{path}: SHA-256 is not the one recorded when it was written")
        if os.path.lexists(dest):
            place.remove(dest)
        meta = bundle.read(path, dest)
        if meta["app"] != module.params["app"]:
            place.remove(dest)
            raise Failure(f"{path}: is a backup of {meta['app']}, not {module.params['app']}")
    except (Failure, OSError) as error:
        module.fail_json(msg=str(error))
    unpacked = os.path.join(dest, "data")
    del meta["entries"]
    module.exit_json(changed=True, meta=meta, size=bundle.tree_size(unpacked))


if __name__ == "__main__":
    main()
