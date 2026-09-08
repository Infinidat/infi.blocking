import sys

import gevent  # noqa: F401 - importing this module verifies the optional extra

from .background import make_gevent_thread_pool_runner
from .rpc import ChildServer, Server as StandardServer, timeout_exceptions
from .transport import Client as TransportClient


make_background_runner = make_gevent_thread_pool_runner


class Server(StandardServer):
    background_runner_factory = staticmethod(make_gevent_thread_pool_runner)


class Client(TransportClient):
    def call(self, method_name, *args):
        # multiprocessing.connection performs some reads directly on a file
        # descriptor, outside gevent's socket wrappers. Running the complete
        # call in the hub thread pool keeps those waits cooperative regardless
        # of whether the application has applied gevent monkey-patching.
        succeeded, result, traceback = gevent.get_hub().threadpool.apply(
            _call_in_thread,
            (self, method_name) + args,
        )
        if not succeeded:
            raise result.with_traceback(traceback)
        return result


def _call_in_thread(client, method_name, *args):
    try:
        return True, TransportClient.call(client, method_name, *args), None
    except BaseException as error:
        return False, error, sys.exc_info()[2]
