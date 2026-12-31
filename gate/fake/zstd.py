"""bundle.Zstd without a program: the content passes through as it is."""
import contextlib

from labrack.bundle import BundleError


class Zstd:
    def __init__(self, act=lambda: None):
        self.act = act  # called when a bundle is about to be written

    def is_installed(self):
        return True

    @contextlib.contextmanager
    def writer(self, out):
        with open(out, "wb", closefd=False) as file:
            self.act()
            yield file

    @contextlib.contextmanager
    def reader(self, source):
        yield source


def fail():
    raise BundleError("zstd: forced zstd failure")
