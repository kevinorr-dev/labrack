#!/usr/bin/python
"""Unpack a bundle into a new 0700 staging directory, refusing anything a backup would not contain."""
import os

from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.labrack import Failure, bundle


def main():
    module = AnsibleModule({"path": {"type": "str", "required": True}, "dest": {"type": "str", "required": True},
                            "app": {"type": "str", "required": True}, "sha256": {"type": "str"}})
    dest = module.params["dest"]
    try:
        meta = bundle.unpack(module.params["path"], dest, module.params["app"], module.params["sha256"], bundle.Zstd())
    except (Failure, OSError) as error:
        module.fail_json(msg=str(error))
    unpacked = os.path.join(dest, "data")
    del meta["entries"]
    module.exit_json(changed=True, meta=meta, size=bundle.tree_size(unpacked))


if __name__ == "__main__":
    main()
