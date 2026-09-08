Overview
========
This is an Infinidat project.

Usage
-----
``infi.blocking`` runs a Python callable in a separate local process and
returns its result or re-raises its exception in the caller. The public entry
point is ``make_blocking``; lower-level context managers are available for
applications that want to reuse a worker.

The parent and worker communicate over an authenticated loopback connection.
No external RPC framework is required. Install the ``gevent`` extra when RPC
waits must yield to a gevent event loop. The former ``gevent_rpc`` extra name
remains available as a compatibility alias.

Applications that need gevent inside the worker can pass a dictionary of
``gevent.monkey.patch_all`` options as ``patch_gevent`` to ``worker_context``.
The patch is applied on the worker main thread before the worker accepts its
first call.

Checking out the code
=====================
Run the following commands:

    easy_install -U infi.projector
    projector devenv build

Python Support
==============
Python 3.11 and newer are supported.
