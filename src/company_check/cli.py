"""Command line entry point."""

import argparse


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="company-check", description="Check Romanian companies from Telegram.")
    parser.parse_args(argv)
    parser.print_help()
