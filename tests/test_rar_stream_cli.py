"""Option plumbing and pre-fork guard; no FUSE mount is performed."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'core'))

from ratarmountcore.utils import RatarmountError

from ratarmount import CLIHelpers
from ratarmount.cli import create_parser


def test_cli_default_and_opt_in_option():
    parser = create_parser(useColor=False)
    for options, enabled in (([], False), (['--rar-stream-reuse', '-f'], True)):
        args = parser.parse_args([*options, 'archive.rar'])
        CLIHelpers.process_trivial_parsed_arguments(args)
        assert CLIHelpers.parsed_args_to_options(args)['rarStreamReuse'] is enabled


def test_reuse_rejects_background_mount_before_construction():
    pytest.importorskip('mfusepy', exc_type=ImportError)
    from ratarmount.actions import create_fuse_mount

    args = create_parser(useColor=False).parse_args(['--rar-stream-reuse', 'archive.rar'])
    with pytest.raises(RatarmountError, match='requires --foreground'):
        create_fuse_mount(args)
