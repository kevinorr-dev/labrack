"""App manifests (`ansible/roles/<category>/<role>/apps/<app>.yml`), and the settings and secrets they describe."""
import re

import yaml

from . import Failure

ID = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
NAME = re.compile(r"[a-z][a-z0-9_]*")
TARGETS = ("docker-lxc",)
TYPES = {"string": str, "path": str, "integer": int, "port": int, "boolean": bool}


class _Loader(yaml.SafeLoader):
    """Safe YAML that refuses a key given twice, instead of keeping the last one, and half a character.

    JSON writes an emoji as two escapes. PyYAML keeps them as two halves, and the YAML library of Ansible refuses them.
    """

    def construct_scalar(self, node):
        value = super().construct_scalar(node)
        if isinstance(value, str) and re.search(r"[\ud800-\udfff]", value):
            raise yaml.constructor.ConstructorError(None, None, "half a character", node.start_mark)
        return value

    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=True) for key, _ in node.value]
        for i, key in enumerate(keys):
            if key in keys[:i]:
                raise yaml.constructor.ConstructorError(None, None, f"{key!r} is given twice",
                                                          node.value[i][0].start_mark)
        return super().construct_mapping(node, deep)


def load_yaml(path):
    """The mapping in a YAML file. An empty file is an empty mapping. Errors never quote the file's values."""
    try:
        with open(path, encoding="utf-8") as file:
            data = yaml.load(file, _Loader)
    except yaml.MarkedYAMLError as error:
        where = f" at line {error.problem_mark.line + 1}" if error.problem_mark else ""
        raise Failure(f"{path}: not valid YAML{where}") from None
    except (OSError, ValueError, TypeError, yaml.YAMLError) as error:
        raise Failure(f"{path}: can't be read: {type(error).__name__}") from None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise Failure(f"{path}: must be a mapping")
    return data


def find(engine, app):
    """The one manifest for an app ID."""
    if not ID.fullmatch(app):
        raise Failure(f"{app!r} is not an app ID: use lowercase letters, digits and single hyphens")
    found = sorted((engine / "ansible/roles").glob(f"*/*/apps/{app}.yml"))
    if not found:
        raise Failure(f"no app {app} in this engine (nothing matches ansible/roles/*/*/apps/{app}.yml)")
    if len(found) > 1:
        raise Failure(f"app {app} has {len(found)} manifests: "
                      + ", ".join(str(path.relative_to(engine)) for path in found))
    return found[0]


def load(engine, app):
    """An app's validated manifest, and the directory of its role."""
    path = find(engine, app)
    manifest = load_yaml(path)
    problems = validate(manifest)
    if problems:
        raise Failure(f"{path}: " + "; ".join(problems))
    return manifest, path.parent.parent


class _Check:
    """Collects every problem in a manifest, each with where it is."""

    def __init__(self):
        self.problems = []

    def keys(self, where, value, required, optional=()):
        if not isinstance(value, dict):
            self.problems.append(f"{where} must be a mapping")
            return False
        self.problems += [f"{where} lacks {key}" for key in required if key not in value]
        self.problems += [f"{where} has unknown key {key!r}" for key in value if key not in (*required, *optional)]
        return all(key in value for key in required)

    def that(self, ok, problem):
        if not ok:
            self.problems.append(problem)

    def text(self, where, value, pattern=r"\S(.*\S)?"):
        self.that(isinstance(value, str) and re.fullmatch(pattern, value), f"{where} is not valid: {value!r}")

    def named(self, where, value):
        """The items of a mapping whose keys are plain names."""
        if not isinstance(value, dict):
            self.problems.append(f"{where} must be a mapping")
            return []
        for name in value:
            self.text(f"a name in {where}", name, NAME.pattern)
        return value.items()


IMAGE = r"[a-z0-9.-]+\.[a-z0-9.-]+(:\d+)?(/[a-z0-9._-]+)+"


def _debian(check, where, value, extra=()):
    if check.keys(where, value, (*extra, "url", "suite", "package"), ("component",)):
        check.text(f"{where}.url", value["url"], r"https?://\S+")
        for key in ("suite", "package", "component"):
            check.text(f"{where}.{key}", value.get(key, "main"), r"[A-Za-z0-9][A-Za-z0-9.+/_-]*")


def validate(manifest):
    """Every problem in a manifest, as readable lines."""
    check = _Check()
    if not check.keys("manifest", manifest,
                      ("schema", "name", "summary", "homepage", "upstream", "targets", "components", "ports", "volumes",
                       "health"), ("settings", "secrets")):
        return check.problems
    check.that(manifest["schema"] == 1, f"schema must be 1, not {manifest['schema']!r}")
    check.text("name", manifest["name"])
    check.text("summary", manifest["summary"])
    check.text("homepage", manifest["homepage"], r"https://\S+")
    targets = manifest["targets"]
    check.that(isinstance(targets, list) and targets and all(target in TARGETS for target in targets),
               f"targets must list some of {', '.join(TARGETS)}")

    upstream = manifest["upstream"]
    if isinstance(upstream, str):
        check.text("upstream", upstream, r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
    elif isinstance(upstream, dict) and upstream.get("source") == "oci":
        if check.keys("upstream", upstream, ("source", "image")):
            check.text("upstream.image", upstream["image"], IMAGE)
    elif isinstance(upstream, dict) and upstream.get("source") == "debian":
        _debian(check, "upstream", upstream, ("source",))
    else:
        check.problems.append("upstream must be a GitHub owner/name, or have source oci or debian")

    components = check.named("components", manifest["components"])
    check.that(components, "components must name at least one")
    for name, item in components:
        where = f"components.{name}"
        if isinstance(item, dict) and item.get("type") == "oci":
            if check.keys(where, item, ("type", "image", "tag")):
                check.text(f"{where}.image", item["image"], IMAGE)
                check.text(f"{where}.tag", item["tag"], r"[A-Za-z0-9_.{}-]+")
        elif isinstance(item, dict) and item.get("type") == "deb":
            _debian(check, where, item, ("type",))
        else:
            check.problems.append(f"{where} must have type oci or deb")

    settings = dict(check.named("settings", manifest.get("settings", {})))
    for name, item in settings.items():
        where = f"settings.{name}"
        if not check.keys(where, item, ("type", "default", "description"), ("min", "max", "choices")):
            continue
        check.text(f"{where}.description", item["description"])
        if item["type"] not in TYPES:
            check.problems.append(f"{where}.type must be one of {', '.join(TYPES)}")
            continue
        valid = True
        for bound in ("min", "max"):
            if bound in item and (item["type"] not in ("integer", "port") or type(item[bound]) is not int):
                check.problems.append(f"{where}.{bound} must be an integer on an integer or port setting")
                valid = False
        if "choices" in item and (not isinstance(item["choices"], list) or not item["choices"]
                                  or any(type(choice) is not TYPES[item["type"]] for choice in item["choices"])):
            check.problems.append(f"{where}.choices must list {item['type']} values")
            valid = False
        if valid:
            if "min" in item and "max" in item and item["min"] > item["max"]:
                check.problems.append(f"{where}.min must not exceed max")
            problem = _setting_problem(item, item["default"])
            check.that(not problem, f"{where}.default {problem}")
    for name, item in check.named("secrets", manifest.get("secrets", {})):
        if check.keys(f"secrets.{name}", item, ("description",), ("pattern",)):
            check.text(f"secrets.{name}.description", item["description"])
            try:
                re.compile(item.get("pattern", ""))
            except (re.error, TypeError):
                check.problems.append(f"secrets.{name}.pattern is not a regular expression")

    ports = dict(check.named("ports", manifest["ports"]))
    for name, item in ports.items():
        if check.keys(f"ports.{name}", item, ("container", "setting", "scheme")):
            check.that(_is_port(item["container"]), f"ports.{name}.container is not a port")
            check.text(f"ports.{name}.scheme", item["scheme"], r"[a-z][a-z0-9+-]*")
            check.that(settings.get(item["setting"], {}).get("type") == "port",
                       f"ports.{name}.setting must name a setting of type port")
    for name, target in check.named("volumes", manifest["volumes"]):
        check.text(f"volumes.{name}", target, r"/[^\s:]+")

    health = manifest["health"]
    if check.keys("health", health, ("port", "path", "timeout")):
        check.that(ports.get(health["port"], {}).get("scheme") in ("http", "https"),
                   "health.port must name an http or https port")
        check.text("health.path", health["path"], r"/\S*")
        check.that(type(health["timeout"]) is int and health["timeout"] > 0, "health.timeout must be in seconds")
    return check.problems


def _is_port(value):
    return type(value) is int and 0 < value < 65536


def _setting_problem(item, value):
    kind = item["type"]
    if type(value) is not TYPES[kind]:
        return f"must be a {kind}"
    if kind == "port" and not _is_port(value):
        return "must be a port from 1 to 65535"
    if kind in ("string", "path") and re.search(r"[\x00-\x1f\x7f]", value):
        return "must not hold control characters"
    if kind == "path" and value and (not value.startswith("/") or ".." in value.split("/")):
        return "must be an absolute path"
    if "choices" in item and value not in item["choices"]:
        return f"must be one of {', '.join(map(str, item['choices']))}"
    if "min" in item and value < item["min"] or "max" in item and value > item["max"]:
        return f"must be from {item.get('min', 'any')} to {item.get('max', 'any')}"
    return None


def settings(manifest, path):
    """The app's settings: its defaults, with those from settings.yml over them."""
    schema, given = manifest.get("settings", {}), load_yaml(path)
    problems = [f"{name!r} is not a setting of {manifest['name']}" for name in given if name not in schema]
    for name in schema.keys() & given.keys():
        problem = _setting_problem(schema[name], given[name])
        if problem:
            problems.append(f"{name} {problem}")
    values = {name: item["default"] for name, item in schema.items()} | given
    used = {}
    for name in (name for name, item in schema.items() if item["type"] == "port"):
        other = used.setdefault(values[name], name)
        if other != name:
            problems.append(f"{other} and {name} are both {values[name]}")
    if problems:
        raise Failure(f"{path}: " + "; ".join(sorted(problems)))
    return values


def secrets(manifest, path):
    """The app's secrets. A problem names the secret, never its value."""
    schema, given = manifest.get("secrets", {}), load_yaml(path)
    problems = [f"{name!r} is not a secret of {manifest['name']}" for name in given if name not in schema]
    for name in schema.keys() & given.keys():
        if not isinstance(given[name], str) or not given[name].strip():
            problems.append(f"{name} must be text, in quotes if it looks like a number")
        elif not re.fullmatch(schema[name].get("pattern", r"[\s\S]*"), given[name]):
            problems.append(f"{name} must be {schema[name]['description']}")
    if problems:
        raise Failure(f"{path}: " + "; ".join(sorted(problems)))
    return given


def mounts(manifest, values):
    """Host directories outside the instance that the app uses: its settings of type path that are set."""
    return {name: values[name] for name, item in manifest.get("settings", {}).items()
            if item["type"] == "path" and values[name]}
