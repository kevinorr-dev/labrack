"""Filters for Compose templates."""
import json
import re


def compose_string(value):
    """Any value as a quoted YAML string that Compose takes literally: it would expand a lone $."""
    text = str(value).lower() if isinstance(value, bool) else str(value)
    text = json.dumps(text, ensure_ascii=False).replace("$", "$$")
    # JSON's own escapes for a character like an emoji are two halves, which YAML refuses.
    return re.sub(r"[^ -~]", lambda match: f"\\U{ord(match[0]):08x}", text)


class FilterModule:
    def filters(self):
        return {"compose_string": compose_string}
