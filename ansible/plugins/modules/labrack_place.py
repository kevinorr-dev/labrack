#!/usr/bin/python
"""Swap staged files into an instance, or put back what was there."""
from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.labrack import Failure, place


def main():
    module = AnsibleModule({"instance": {"type": "str", "required": True}, "old": {"type": "str", "required": True},
                            "staging": {"type": "str"}, "mounts": {"type": "dict", "default": {}},
                            "state": {"choices": ["placed", "undone"], "default": "placed"}},
                           required_if=[("state", "placed", ("staging",))])
    values = module.params
    try:
        if values["state"] == "undone":
            place.undo(values["instance"], values["old"])
        else:
            place.swap(values["instance"], values["staging"], values["old"], values["mounts"])
    except (Failure, OSError) as error:
        module.fail_json(msg=str(error))
    module.exit_json(changed=True)


if __name__ == "__main__":
    main()
