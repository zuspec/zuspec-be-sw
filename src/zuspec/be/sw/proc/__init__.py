"""C from the processes of a module read by ``zuspec-fe-sv``.

- :mod:`.types`: packed types as C types, with pack and unpack functions
- :mod:`.widths`: the SystemVerilog type (width and sign) of an expression
- :mod:`.expr`: expressions as C text
- :mod:`.stmts`: statements and functions
- :mod:`.objects`: objects outside a module that it calls, as C the user writes
- :mod:`.pform`: processes that wait in ``get`` and ``put``, and their channels
- :mod:`.gform`: modules of guarded actions, clock by clock
  or many clocks at once, and their channels
- :mod:`.pruns`: a process of the P-form among those that do many clocks at once

What cannot be translated is refused with a :class:`ProcError` that names the
source line; nothing is left out of the C silently.
"""
from .expr import PRELUDE, ExprEmitter
from .gform import GChannel, GformProgram, RunChannel
from .pform import Channel, Loop, PformProgram, beat_ports
from .types import ProcError, Ty, TypeTable
from .widths import Scope, selfdet

__all__ = ["Channel", "ExprEmitter", "GChannel", "GformProgram", "Loop", "PRELUDE", "PformProgram",
           "ProcError", "RunChannel", "Scope", "Ty", "TypeTable", "beat_ports", "selfdet"]
