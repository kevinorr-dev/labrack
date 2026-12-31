"""What the engine reaches outside its own process, and one way to replace all of it: tests pass fakes."""
from typing import NamedTuple

from .bundle import Zstd
from .containers import Docker
from .fetch import Web
from .playbooks import Ansible


class Outside(NamedTuple):
    ansible: Ansible
    docker: Docker
    web: Web
    zstd: Zstd


def real():
    web = Web()
    return Outside(Ansible(web), Docker(), web, Zstd())
