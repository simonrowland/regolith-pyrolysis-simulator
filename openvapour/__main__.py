"""Command line for private engine installs."""

import argparse
from pathlib import Path

from .install.command import install


if __name__ == "__main__":
    parser = argparse.ArgumentParser(prog="python -m openvapour")
    command = parser.add_subparsers(required=True).add_parser("install")
    command.add_argument("key", choices=("thermoengine", "vaporock", "magemin", "alphamelts", "petthermotools"))
    command.add_argument("--root", type=Path)
    command.add_argument("--registry", type=Path)
    install(**vars(parser.parse_args()))
