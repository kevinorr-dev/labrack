"""The entry point that `bin/labrack` starts: `python3 -I node --work <its temporary directory> <arguments>`."""
import sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path[0] = str(Path(__file__).resolve().parent.parent)  # the archive, in which this is the package `node`

from node import cli  # noqa: E402

if __name__ == "__main__":
    sys.exit(cli.main(sys.argv[1:]))
