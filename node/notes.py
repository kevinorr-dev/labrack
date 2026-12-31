"""The block that Labrack manages in a guest's Proxmox Notes. What the guest says is not trusted.

The rest of the Notes is the operator's: it is never changed, and never cut to make room.
"""
import ipaddress
import json
import re
from urllib.parse import urlsplit

from . import Failure, guests

START, END = "<!-- labrack:notes:start -->", "<!-- labrack:notes:end -->"
LIMIT = 64 << 10  # bytes of JSON from a guest
LONGEST = 8192  # characters that Proxmox takes
ATTEMPTS = 3
PLAIN = re.compile(r"v?[0-9]+(?:\.[0-9]+)*(?:-[A-Za-z0-9.-]+)?|[a-z0-9]+(?:-[a-z0-9]+)*")
NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def parse(payload):
    """The instances in the output of `rack status --json`: one JSON object on each line."""
    if len(payload) > LIMIT:
        raise Failure(f"the guest's status is larger than {LIMIT} bytes")

    def unique(pairs):
        found = dict(pairs)
        if len(found) != len(pairs):
            raise ValueError("a key is given twice in one object")
        return found
    try:
        found = [json.loads(line, object_pairs_hook=unique) for line in payload.decode().splitlines() if line.strip()]
        for item in found:
            _check(item)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        raise Failure(f"the guest's status is not valid: {type(error).__name__}: {str(error)[:200]}") from None
    return found


def _check(item):
    for key in ("app", "instance"):
        if not isinstance(item[key], str) or not NAME.fullmatch(item[key]):
            raise ValueError(f"{key} is not a name")
    for key in ("app_version", "status", "engine_release"):
        if not isinstance(item.get(key), (str, type(None))):
            raise ValueError(f"{key} is not text")
    if not isinstance(item.get("pending_operation"), (dict, type(None))):
        raise ValueError("pending_operation is not an object")
    for port in item.get("ports", {}).values():
        if type(port["port"]) is not int or not 0 < port["port"] < 65536:
            raise ValueError("a port is not a port number")
        if not isinstance(port["scheme"], str):
            raise ValueError("a scheme is not text")


def escape(text):
    """Text that Markdown and HTML show as it is, on one line. It can't hold a marker of the block either."""
    text = re.sub(r"[\x00-\x20\x7f-\x9f\u2028\u2029]+", " ", str(text)).strip()
    if PLAIN.fullmatch(text):
        return text
    text = re.sub(r"[!-%'-/:;=?@\[-`{-~]", r"\\\g<0>", text)
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(url):
    """A link to a page, and to nothing else that a browser might open or run."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc \
            or not re.fullmatch(r"[A-Za-z0-9.:/\[\]-]+", url):
        raise Failure(f"{url!r} is not a plain http or https address")
    return f"<{url}>"


def block(found, address):
    """The managed block, for a guest at an address that Proxmox gave."""
    address = str(ipaddress.ip_address(address))
    lines = [START]
    for item in found:
        name = item["app"] + ("" if item["instance"] == "default" else f" ({item['instance']})")
        lines += [f"### {name}", "", f"- Version: {escape(item.get('app_version') or 'none')}, "
                  f"{escape(item.get('status') or 'unknown')}"]
        for label, port in item.get("ports", {}).items():
            where = f"{address}:{port['port']}"
            lines.append(f"- {escape(label)}: " + (link(f"{port['scheme']}://{where}")
                                                   if port["scheme"] in ("http", "https")
                                                   else f"{where} ({escape(port['scheme'])})"))
        lines += [f"- Engine: {escape(item.get('engine_release') or 'none')}", ""]
    return "\n".join([*lines, "Labrack writes this block. Text outside it is yours.", END])


def splice(text, managed):
    """The Notes with the block replaced, or added at the end. Everything outside it stays as it is."""
    starts, ends = text.count(START), text.count(END)
    if starts == ends == 0:
        kept = text.rstrip("\n")
        whole = f"{kept}\n\n{managed}" if kept else managed
    elif starts == ends == 1 and text.index(START) < text.index(END):
        whole = text[:text.index(START)] + managed + text[text.index(END) + len(END):]
    else:
        raise Failure("the Notes don't hold exactly one start and one end marker of Labrack's block; correct them")
    if len(whole) > LONGEST:
        raise Failure(f"the Notes would have {len(whole)} characters, and Proxmox takes {LONGEST}")
    return whole


def address_of(pve, vmid):
    """The guest's IPv4 address on eth0, as Proxmox sees it, or None."""
    for interface in pve.get(guests.path(pve, vmid, "interfaces")) or []:
        if interface.get("name") == "eth0" and interface.get("inet"):
            return str(ipaddress.ip_interface(interface["inet"]).ip)
    return None


def refresh(pve, vmid, found):
    """Write the block, on the configuration that was just read: `digest` makes Proxmox refuse a newer one."""
    address = address_of(pve, vmid)
    if not address:
        raise Failure("the guest has no IPv4 address")
    managed = block(found, address)
    for attempt in range(1, ATTEMPTS + 1):
        config = pve.get(guests.path(pve, vmid, "config"))
        guests.check_owned(vmid, config)
        before = config.get("description") or ""
        after = splice(before, managed)
        if after.rstrip("\n") == before.rstrip("\n"):
            return
        try:
            pve.set(guests.path(pve, vmid, "config"), description=after, digest=config["digest"])
            return
        except Failure:
            if attempt == ATTEMPTS or pve.get(guests.path(pve, vmid, "config"))["digest"] == config["digest"]:
                raise  # it was refused for another reason than a change by someone else
