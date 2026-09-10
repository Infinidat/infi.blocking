import functools
import logging
import pickle
import sys
import time

import tblib

from .transport import Client as TransportClient
from .transport import Server as TransportServer
from .transport import timeout_exceptions
from .background import make_thread_runner


logger = logging.getLogger(__name__)

make_background_runner = make_thread_runner


class Base(TransportServer):
    pass


class ServerMixin(object):
    def wait_for_worker(self, timeout=None, worker=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while self._client_port is None:
            if worker is not None and not worker.is_running():
                raise worker.get_startup_error()
            if deadline is not None and time.monotonic() >= deadline:
                from .worker import Timeout
                raise Timeout("worker did not start before the timeout")
            self._sleep(0.01)

    def _sleep(self, seconds):
        time.sleep(seconds)

    def ack(self, client_port, client_authkey):
        logger.debug("server {} got ack".format(self._id))
        self._client_port = client_port
        self._client_authkey = client_authkey

    def log(self, log_record):
        try:
            record = pickle.loads(log_record)
            if record.exc_info:
                record.exc_info = (
                    record.exc_info[0],
                    record.exc_info[1],
                    record.exc_info[2].as_traceback(),
                )
            logging.getLogger(record.name).handle(record)
        except Exception as error:
            logger.error(
                "failed to handle a worker log record: %s",
                "{}.{}".format(error.__class__.__module__, error.__class__.__name__),
                exc_info=False,
            )

    def get_child_port(self):
        return self._client_port

    def get_child_authkey(self):
        return self._client_authkey


class Server(Base, ServerMixin):
    allowed_methods = frozenset(("ack",))

    def __init__(self):
        super(Server, self).__init__()
        self._client_port = None
        self._client_authkey = None


class LoggingServer(Base, ServerMixin):
    allowed_methods = frozenset(("log",))


def rpc_result(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            result = dict(code='success', result=func(*args, **kwargs))
        except BaseException:
            _type, value, _tb = sys.exc_info()
            logger.error(
                "child RPC callable failed with %s",
                "{}.{}".format(_type.__module__, _type.__name__),
                exc_info=False,
            )
            exc_info = (_type, value, tblib.Traceback(_tb))
            result = dict(code='error', result=exc_info)
        logger.debug("returning child RPC result with status %s", result["code"])
        return pickle.dumps(result, protocol=pickle.HIGHEST_PROTOCOL)
    return wrapper


class ChildServerMixin(object):
    @rpc_result
    def run_method(self, instance, method_name, args, kwargs):
        instance = pickle.loads(instance)
        method_name = pickle.loads(method_name)
        args = pickle.loads(args)
        kwargs = pickle.loads(kwargs)
        method = getattr(instance, method_name)
        logger.debug("running child method %s", method_name)
        return method(*args, **kwargs)

    @rpc_result
    def run_func(self, target, args, kwargs):
        target = pickle.loads(target)
        args = pickle.loads(args)
        kwargs = pickle.loads(kwargs)
        logger.debug(
            "running child function %s",
            getattr(target, "__qualname__", target.__class__.__name__),
        )
        return target(*args, **kwargs)

    def shutdown(self):
        logger.debug('child server {!r} shutting down'.format(self.get_id()))
        self.request_stop(graceful=True)


class ChildServer(Base, ChildServerMixin):
    allowed_methods = frozenset(("run_method", "run_func", "shutdown"))


class Client(TransportClient):
    pass
