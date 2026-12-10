"""`python -m localwhisper`: run the daemon; `--version` prints the version."""

import argparse
import importlib
import sys

from . import __version__
from .log import install_excepthooks


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m localwhisper",
        description="local-whisper dictation daemon. Daemon options are handled by localwhisper.daemon.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="store_true", help="print the version and exit")
    args, rest = parser.parse_known_args(argv)
    if args.version:
        print(f"local-whisper {__version__}")
        return 0
    install_excepthooks()               # a traceback must reach the journal at err priority (see log.py)
    try:
        daemon = importlib.import_module("localwhisper.daemon")
    except ModuleNotFoundError as exc:
        if exc.name != "localwhisper.daemon":
            raise
        print("local-whisper: this build has no daemon module (localwhisper.daemon)", file=sys.stderr)
        return 2
    return daemon.main(rest)


if __name__ == "__main__":
    sys.exit(main())
