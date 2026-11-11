"""MulRef: reference packets made of verbatim excerpts of historical step definitions, chosen by gap-guided retrieval.

    task = multiref.load_task(inputs_dir / h16)      # see multiref.task for the layout of one target's inputs
    packet = multiref.build_packet(task)             # bytes
"""
from .builder import build_packet
from .task import load_task

__version__ = "1.0"
__all__ = ["build_packet", "load_task"]
