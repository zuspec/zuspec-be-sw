"""C from the processes of a module read by ``zuspec-fe-sv``.

- :mod:`.types`: packed types as C types, with pack and unpack functions
- :mod:`.widths`: the SystemVerilog type (width and sign) of an expression
- :mod:`.expr`: expressions as C text

What cannot be translated is refused with a :class:`ProcError` that names the
source line; nothing is left out of the C silently.
"""
from .expr import PRELUDE, ExprEmitter
from .types import ProcError, Ty, TypeTable
from .widths import Scope, selfdet

__all__ = ["ExprEmitter", "PRELUDE", "ProcError", "Scope", "Ty", "TypeTable", "selfdet"]
