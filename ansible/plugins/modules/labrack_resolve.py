#!/usr/bin/python
"""Resolve the newest stable release of an app and its pinned components, or of the Labrack engine."""
from ansible.module_utils.basic import AnsibleModule
from ansible.module_utils.labrack import Failure, fetch, resolve


def main():
    module = AnsibleModule({"upstream": {"type": "raw"}, "components": {"type": "dict"}, "engine": {"type": "str"}},
                           mutually_exclusive=[("upstream", "engine")], required_one_of=[("upstream", "engine")],
                           supports_check_mode=True)
    try:
        if module.params["engine"]:
            found = resolve.engine(fetch.Web(), module.params["engine"])
        else:
            found = resolve.app(fetch.Web(), module.params["upstream"], module.params["components"])
    except Failure as error:
        module.fail_json(msg=str(error))
    module.exit_json(changed=False, found=found)


if __name__ == "__main__":
    main()
