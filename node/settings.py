"""Where a setting comes from: a flag, else LABRACK_<NAME> in the environment, else labrack.env, else its default."""
import ipaddress
import re

from . import Failure

NEW_GUEST = ("name", "target", "storage", "bridge", "vlan", "ip", "restore")  # only `up` has these flags
DEFAULTS = {"target": "docker-lxc", "bridge": "vmbr0", "ip": "dhcp"}
NAME = r"[a-z0-9]+(?:-[a-z0-9]+)*"
LINE = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)")


def _name(value):
    if len(value) > 40 or not re.fullmatch(NAME, value):
        raise ValueError("use lowercase letters, digits and single hyphens")
    return value


def _hostname(value):
    if len(value) > 63 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", value):
        raise ValueError("use letters, digits and hyphens")
    return value


def _number(low, high):
    def check(value):
        if not re.fullmatch(r"[0-9]{1,9}", value) or not low <= int(value) <= high:
            raise ValueError(f"give a number from {low} to {high}")
        return int(value)
    return check


def _word(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", value):
        raise ValueError("use letters, digits, dots, hyphens and underscores")
    return value


def _host(value):
    if not re.fullmatch(r"(?:[\w.-]+@)?[\w.:%-]+", value) or value.startswith("-"):
        raise ValueError("give a host that ssh knows, or user@host")
    return value


def _target(value):
    if value != "docker-lxc":
        raise ValueError("docker-lxc is the only target")
    return value


def _address(value):
    """dhcp, or an address as Proxmox writes it, which can bring a DNS server: the node's own may be out of reach."""
    if value == "dhcp":
        return value
    try:
        match = re.fullmatch(r"([0-9.]+/[0-9]+),gw=([0-9.]+)(?:,dns=([0-9.]+))?", value)
        if not match or ipaddress.IPv4Address(match[2]) not in ipaddress.IPv4Interface(match[1]).network:
            raise ValueError
        ipaddress.IPv4Address(match[3] or match[2])
    except ValueError:
        raise ValueError("give dhcp, or <address>/<prefix>,gw=<gateway>[,dns=<server>], such as "
                         "192.0.2.10/24,gw=192.0.2.1") from None
    return value


def _yes(value):
    if value not in ("0", "1"):
        raise ValueError("give 1 or 0")
    return value == "1"


CHECKS = {"name": _hostname, "target": _target, "instance": _name, "vmid": _number(100, 999999999), "node": _word,
          "storage": _word, "bridge": _word, "vlan": _number(1, 4094), "ip": _address, "restore": str,
          "pve_host": _host, "yes": _yes,
          "channel": str, "archive": str, "ref": str, "sha256": str}  # bin/labrack has used and checked the last four


def parse_file(text, path):
    """The settings in a labrack.env: NAME=value lines, optionally quoted. Nothing in it is run."""
    found = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = LINE.fullmatch(line)
        name = match and match[1].removeprefix("LABRACK_").lower()
        if not match or not match[1].startswith("LABRACK_") or name not in CHECKS:
            raise Failure(f"{path}, line {number}: is not LABRACK_<SETTING>=<value>, with one of "
                          + ", ".join(sorted(CHECKS)).upper())
        value = match[2].strip()
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        found[name] = value
    return found


def resolve(flags, environ, file, path="labrack.env"):
    """What was set, checked, and None for the rest. `flags` has None for a flag that wasn't given, and `file` is the
    text of labrack.env.

    A flag that is empty is refused, because it is most likely an unset variable. An empty variable counts as unset.
    """
    written, found = parse_file(file, path), {}
    for name, check in CHECKS.items():
        flag, variable = f"--{name.replace('_', '-')}", f"LABRACK_{name.upper()}"
        if flags.get(name) is not None:
            source, value = flag, flags[name]
            if value == "":
                raise Failure(f"{flag} is empty: give a value, or leave {flag} out")
        elif environ.get(variable):
            source, value = variable, environ[variable]
        else:
            source, value = f"{variable} in {path}", written.get(name)
        if not value:
            found[name] = None
            continue
        try:
            found[name] = check(str(value))
        except ValueError as error:
            raise Failure(f"{source}: {value!r} is not valid: {error}") from None
    return found


def with_defaults(found):
    """The node that does the work fills in the defaults, because its own labrack.env comes before them."""
    return {name: DEFAULTS.get(name) if value is None else value for name, value in found.items()}
