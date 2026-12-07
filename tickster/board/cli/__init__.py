"""Board CLI commands.

This package contains the CLI presentation layer for board commands.
Each command is a thin wrapper that handles console I/O and delegates
business logic to the service layer.
"""

from tickster.board.cli.add_item import cmd_add_item
from tickster.board.cli.apply import cmd_apply
from tickster.board.cli.config_cmd import cmd_config
from tickster.board.cli.delete import cmd_delete
from tickster.board.cli.init import cmd_init
from tickster.board.cli.list_cmd import cmd_list
from tickster.board.cli.rename import cmd_rename
from tickster.board.cli.scan import cmd_scan
from tickster.board.cli.status import cmd_status
from tickster.board.cli.sync import cmd_sync
from tickster.board.cli.sync_config import cmd_sync_config
from tickster.board.cli.templates import cmd_macros, cmd_templates

__all__ = [
    "cmd_add_item",
    "cmd_apply",
    "cmd_config",
    "cmd_delete",
    "cmd_init",
    "cmd_list",
    "cmd_macros",
    "cmd_rename",
    "cmd_scan",
    "cmd_status",
    "cmd_sync",
    "cmd_sync_config",
    "cmd_templates",
]
