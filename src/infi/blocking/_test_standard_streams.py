"""Import-time stream probe for the worker bootstrap regression tests."""

import sys


# Dependencies such as IPython inspect these streams while being imported.
# A fresh worker imports this module when unpickling the callable, before
# get_standard_stream_state itself can run or repair a broken standard stream.
_STANDARD_STREAM_STATE = {
    name: getattr(sys, name).isatty()
    for name in ("stdin", "stdout", "stderr")
}


def get_standard_stream_state():
    return _STANDARD_STREAM_STATE
