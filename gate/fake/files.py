"""place.copy without a program."""
import shutil


def copy(source, target):
    shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True)
