import sys
import logging
import os
import contextlib

logger = logging.getLogger(__name__)

def get_rpc(gevent_friendly):
    """Return the RPC transport module for the requested mode.

    If the caller asks for the gevent transport and it is not installed, this function
    returns the thread transport instead.
    """
    if gevent_friendly:
        try:
            from infi.blocking import gevent_rpc as rpc
        except ImportError:
            # why: mprpc is an optional extra since the gevent transport became opt-in. A caller
            # that asks for it on an installation without mprpc must keep working, but it must
            # also learn what happened, because under gevent without patch_all() the thread
            # transport uses OS threads and can block the hub.
            logger.warning("The gevent RPC transport is not available. "
                           "The thread transport is used instead. "
                           "To keep the gevent transport, install infi.blocking[gevent_rpc].")
        else:
            return rpc
    from infi.blocking import rpc
    return rpc


def cleanup_tornado_logging():
    from tornado import options
    for handler in list(logging.root.handlers):
        logging.root.removeHandler(handler)
    logging.shutdown()


def setup_log_txt(tempdir):
    filename = os.path.join(tempdir, 'log.txt')
    logging.root.setLevel(logging.DEBUG)
    logging.root.addHandler(logging.FileHandler(filename))


def patch_gevent_on_main_thread(patch_all_kwargs):
    """Monkey-patch gevent from the caller's thread.

    Call this only from the main thread. gevent needs the main thread to install its
    thread bookkeeping. If a patched-in thread calls it, gevent warns and some APIs
    stop working.
    """
    from gevent.monkey import patch_all
    logger.debug("patching gevent on the main thread with %r" % (patch_all_kwargs,))
    patch_all(**patch_all_kwargs)


def main(server_port, logging_port, gevent_friendly, tempdir, worker_id, patch_gevent=None):
    from infi.blocking.worker import LoggingHandler
    rpc = get_rpc(gevent_friendly)

    # tornado creates a StreamHandler
    cleanup_tornado_logging()
    setup_log_txt(tempdir)


    with contextlib.closing(rpc.Client(logging_port)) as logging_client:
        logging.root.addHandler(LoggingHandler(logging_client, worker_id))

        with contextlib.closing(rpc.Client(server_port)) as client:
            child = rpc.ChildServer()
            child.start()

            logger.debug("child process for worker %s started with pid %s " % (worker_id, os.getpid()))
            logger.debug("gevent_friendly: %s" % gevent_friendly)
            # why: the thread transport runs its server on a real OS thread that this call must
            # not turn into a greenlet, so patch after child.start(). Patch before the ack too,
            # because the parent starts dispatching the moment it sees the ack, and a dispatched
            # call would otherwise patch from the server thread and lose gevent's main-thread
            # bookkeeping.
            if patch_gevent is not None:
                patch_gevent_on_main_thread(patch_gevent)
            logger.debug("sending ack")
            client.call('ack', child.get_port())
            logger.debug("ack sent, waiting shutdown")

            child.join()
            logger.debug("shutting down gracefully")
            logging.shutdown()
