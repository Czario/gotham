"""The revised flags, and their former "restated" names."""

import pytest

from gotham.interface.cli.cli_args import build_main_parser


@pytest.mark.parametrize("word", ["revised", "restated"])
def test_both_names_set_the_same_options(word):
    argv = ["--companies", "AAPL", f"--fill-{word}", f"--no-{word}"]
    args = build_main_parser().parse_args(argv)
    assert args.fill_revised and args.no_revised
