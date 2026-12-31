"""A role's Compose template as Ansible renders it, and what Compose then reads."""
import functools
import importlib.util
from pathlib import Path

import jinja2
import yaml
from labrack import Failure, manifest

FILTERS = Path(__file__).resolve().parents[2] / "ansible/plugins/filter/labrack.py"


@functools.cache
def _environment():
    spec = importlib.util.spec_from_file_location("labrack_filters", FILTERS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    environment = jinja2.Environment(undefined=jinja2.StrictUndefined, trim_blocks=True, keep_trailing_newline=True)
    environment.filters.update(module.FilterModule().filters())
    return environment


def render(role, variables):
    """The text of a role's Compose file: its template with its defaults, and over them the variables."""
    defaults = yaml.safe_load((Path(role) / "defaults/main.yml").read_text()) or {}
    try:
        return _environment().from_string(
            (Path(role) / "templates/docker-compose.yml.j2").read_text()).render(defaults | variables)
    except jinja2.TemplateError as error:
        raise Failure(f"Render the Compose file: {error}") from None


def load(text):
    """A Compose file as Compose reads it: $$ is a $, and a lone $ would be a variable."""
    try:
        found = _expanded(yaml.load(text, manifest._Loader))
    except yaml.YAMLError as error:
        raise Failure(f"is not YAML: {error}") from None
    if not isinstance(found, dict) or not isinstance(found.get("services"), dict):
        raise Failure("is not a Compose file: it has no services")
    return found


def _expanded(value):
    if isinstance(value, dict):
        return {key: _expanded(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_expanded(item) for item in value]
    if isinstance(value, str) and "$" in value.replace("$$", ""):
        raise Failure(f"Compose would expand the $ in {value!r}; use the compose_string filter")
    return value.replace("$$", "$") if isinstance(value, str) else value
