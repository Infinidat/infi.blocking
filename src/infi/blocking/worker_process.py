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


def main(server_port, logging_port, gevent_friendly, tempdir, worker_id):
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
            logger.debug("sending ack")
            client.call('ack', child.get_port())
            logger.debug("ack sent, waiting shutdown")

            child.join()
            logger.debug("shutting down gracefully")
            logging.shutdown()
