"""``--fill-aliases`` needs no ``--form`` and is read as its own mode (D-231)."""

import argparse

from gotham.interface.cli.cli_args import require_form_spec


def test_fill_aliases_runs_without_a_form():
    args = argparse.Namespace(
        form=None,
        fix_hierarchy=False,
        profile_only=False,
        fill_revised=False,
        fill_aliases=True,
        cal_q4=False,
        earnings=False,
        pdf=None,
    )
    assert require_form_spec(args) is not None
