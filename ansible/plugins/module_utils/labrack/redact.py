"""The forms a secret can appear in, for Ansible's secret masking. It adds the JSON-escaped forms itself."""
import base64
from urllib.parse import quote


def forms(value, shortest=1):
    """Every text to mask for a value: itself, each of its lines, and its base64 and URL-encoded forms."""
    if isinstance(value, dict):
        return {form for item in value.values() for form in forms(item, shortest)}
    if isinstance(value, list | tuple | set):
        return {form for item in value for form in forms(item, shortest)}
    if value is None or isinstance(value, bool):
        return set()
    text = str(value)
    raw = text.encode(errors="surrogateescape")
    found = {text, *text.splitlines(), base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode(),
             quote(raw, safe=""), quote(raw)}
    return {form for form in found if len(form.strip()) >= shortest}
