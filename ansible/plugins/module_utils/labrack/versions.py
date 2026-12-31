"""Version ordering: SemVer for releases and tags, and dpkg's order for Debian packages."""
import functools
import re

NUMBER = r"(?:0|[1-9][0-9]*)"  # SemVer refuses a leading zero, and \d would take other scripts' digits
PRE = rf"(?:{NUMBER}|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
SEMVER = re.compile(rf"v?({NUMBER}\.{NUMBER}\.{NUMBER})(?:-({PRE}(?:\.{PRE})*))?"
                    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?")


def semver(text):
    """A sort key, or None when the text is not a version. A pre-release sorts below its release."""
    match = SEMVER.fullmatch(text)
    if not match:
        return None
    numbers = tuple(int(part) for part in match[1].split("."))
    pre = tuple((0, int(part), "") if part.isdigit() else (1, 0, part) for part in (match[2] or "").split(".") if part)
    return numbers, not match[2], pre


def is_stable(text):
    key = semver(text)
    return key is not None and key[1]


def _order(char):
    if char == "~":
        return -1
    return ord(char) if char.isalpha() else ord(char) + 256


def _compare_part(a, b):
    """dpkg's verrevcmp: runs of non-digits by character, then runs of digits by value."""
    while a or b:
        text_a, text_b = re.match(r"\D*", a)[0], re.match(r"\D*", b)[0]
        a, b = a[len(text_a):], b[len(text_b):]
        for i in range(max(len(text_a), len(text_b))):
            one = _order(text_a[i]) if i < len(text_a) else 0
            two = _order(text_b[i]) if i < len(text_b) else 0
            if one != two:
                return 1 if one > two else -1
        digits_a, digits_b = re.match(r"\d*", a)[0], re.match(r"\d*", b)[0]
        a, b = a[len(digits_a):], b[len(digits_b):]
        one, two = int(digits_a or 0), int(digits_b or 0)
        if one != two:
            return 1 if one > two else -1
    return 0


def debian_compare(a, b):
    """-1, 0 or 1, as `dpkg --compare-versions` orders them."""
    def split(text):
        # What `dpkg --validate-version` accepts without a warning, but for a "+" before the epoch. The first colon ends
        # the epoch and the last hyphen starts the revision, and what either sets apart can't be empty.
        epoch, rest = text.split(":", 1) if ":" in text else ("0", text)
        upstream, revision = rest.rsplit("-", 1) if "-" in rest else (rest, "0")
        if not (re.fullmatch(r"[0-9]+", epoch) and int(epoch) < 2**31
                and re.fullmatch(r"[0-9][0-9A-Za-z.+~:-]*", upstream) and re.fullmatch(r"[0-9A-Za-z.+~]+", revision)):
            raise ValueError(f"not a Debian version: {text!r}")
        return int(epoch), upstream, revision

    one, two = split(a), split(b)
    if one[0] != two[0]:
        return 1 if one[0] > two[0] else -1
    return _compare_part(one[1], two[1]) or _compare_part(one[2], two[2])


debian_key = functools.cmp_to_key(debian_compare)
