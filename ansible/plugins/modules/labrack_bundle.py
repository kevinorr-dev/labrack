#!/usr/bin/python
"""Write a backup bundle of an instance and read it back."""
from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.labrack import Failure, bundle


def main():
    module = AnsibleModule({"path": {"type": "str", "required": True}, "instance": {"type": "str", "required": True},
                            "meta": {"type": "dict", "required": True}, "replace": {"type": "dict", "default": {}},
                            "mounts": {"type": "dict", "default": {}}})
    values = module.params
    try:
        made = bundle.create(values["path"], values["instance"], values["meta"], bundle.Zstd(), values["replace"],
                             values["mounts"])
    except Failure as error:
        module.fail_json(msg=str(error))
    module.exit_json(changed=True, bundle=made)


if __name__ == "__main__":
    main()
