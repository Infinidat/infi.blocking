import contextlib
import logging
import os

logger = logging.getLogger(__name__)


def get_rpc(gevent_friendly):
    if gevent_friendly:
        from infi.blocking import gevent_rpc as rpc
    else:
        from infi.blocking import rpc
    return rpc


def cleanup_logging():
    for handler in list(logging.root.handlers):
        logging.root.removeHandler(handler)
    logging.shutdown()


def setup_log_txt(tempdir):
    filename = os.path.join(tempdir, 'log.txt')
    logging.root.setLevel(logging.DEBUG)
    handler = logging.FileHandler(filename)
    os.chmod(filename, 0o600)
    logging.root.addHandler(handler)


def patch_gevent_on_main_thread(patch_all_kwargs):
    """Patch gevent before the worker announces that it can accept work."""
    from threading import current_thread, main_thread
    from gevent.monkey import patch_all

    if current_thread() is not main_thread():
        raise RuntimeError("gevent must be patched on the worker main thread")
    logger.debug("patching gevent on the worker main thread")
    patch_all(**patch_all_kwargs)


def main(
    server_port,
    server_authkey,
    logging_port,
    logging_authkey,
    gevent_friendly,
    tempdir,
    worker_id,
    patch_gevent=None,
):
    from infi.blocking.worker import LoggingHandler
    rpc = get_rpc(gevent_friendly)

    cleanup_logging()
    setup_log_txt(tempdir)

    with contextlib.closing(
        rpc.Client(logging_port, logging_authkey, timeout=5)
    ) as logging_client:
        logging_handler = LoggingHandler(
            logging_client,
            worker_id,
            drop_report_path=os.path.join(tempdir, "dropped-logs.txt"),
        )
        logging.root.addHandler(logging_handler)

        with contextlib.closing(
            rpc.Client(server_port, server_authkey, timeout=5)
        ) as client:
            child = rpc.ChildServer()

            logger.debug("child process for worker %s started with pid %s " % (worker_id, os.getpid()))
            logger.debug("gevent_friendly: %s" % gevent_friendly)
            # Patch before ACK so no work can be dispatched too early. The RPC
            # loop then stays on this main thread: gevent subprocess watchers
            # are only supported by the default loop owned by this thread.
            if patch_gevent is not None:
                patch_gevent_on_main_thread(patch_gevent)
            logger.debug("sending ack")
            client.call('ack', child.get_port(), child.get_authkey())
            logger.debug("ack sent, waiting shutdown")

            # The listener was created before monkey-patching and uses the
            # transport's original socket and I/O wait primitives, so serving it
            # here does not depend on gevent-patched threads or sockets.
            child.serve_forever()
            logger.debug("shutting down gracefully")
            logging.shutdown()
