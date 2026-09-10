import sys

import gevent  # noqa: F401 - importing this module verifies the optional extra

from .background import GeventHubDispatcher, make_gevent_thread_pool_runner
from .rpc import ChildServer, LoggingServer as StandardLoggingServer
from .rpc import Server as StandardServer, timeout_exceptions
from .transport import Client as TransportClient
from .transport import TransportTimeout, _clear_exception_frames, _deadline, _remaining


make_background_runner = make_gevent_thread_pool_runner


class _ParentServerMixin(object):
    background_runner_factory = staticmethod(make_gevent_thread_pool_runner)

    def __init__(self, *args, **kwargs):
        self._dispatcher = GeventHubDispatcher()
        super().__init__(*args, **kwargs)

    def _dispatch(self, method_name, args):
        # Native threads only perform I/O. ACK/log handlers, including any
        # application logging handlers they invoke, belong to the owning hub.
        return self._dispatcher.call(super()._dispatch, method_name, args)

    def _log(self, level, message, *args, **kwargs):
        return self._dispatcher.call(super()._log, level, message, *args, **kwargs)

    def _sleep(self, seconds):
        gevent.sleep(seconds)


class Server(_ParentServerMixin, StandardServer):
    pass


class LoggingServer(_ParentServerMixin, StandardLoggingServer):
    pass


class Client(TransportClient):
    def __init__(self, *args, **kwargs):
        from gevent.lock import Semaphore

        super().__init__(*args, **kwargs)
        # A native logging RLock is reentrant for all greenlets on one thread.
        # A persistent connection cannot interleave their requests/responses.
        self._call_lock = Semaphore(1)

    def call(self, method_name, *args):
        # The transport uses original socket I/O and waiting primitives.
        # Running the complete call in the hub thread pool keeps the caller
        # cooperative regardless of the application's monkey-patching.
        acquired = False
        job = None
        try:
            deadline = _deadline(self._timeout)
            acquired = self._call_lock.acquire(timeout=_remaining(deadline))
            if not acquired:
                raise TransportTimeout("RPC client is busy before the call deadline")
            job = gevent.get_hub().threadpool.spawn(
                _call_in_thread,
                self, method_name, deadline, *args,
            )
            # A cancelled caller does not stop its native I/O task. Release the
            # connection only when that task finishes, on the owning hub.
            job.rawlink(lambda completed: self._call_lock.release())
            succeeded, result, traceback = job.get()
            if not succeeded:
                raise result.with_traceback(traceback)
            return result
        except BaseException as error:
            _clear_exception_frames(error)
            raise
        finally:
            args = ()
            if acquired and job is None:
                self._call_lock.release()
            # A cancelled caller's traceback must not retain a future that can
            # later contain a successful (potentially sensitive) RPC result.
            job = None


def _call_in_thread(client, method_name, deadline, *args):
    try:
        return True, client._call_with_deadline(method_name, args, deadline), None
    except BaseException as error:
        return False, error, sys.exc_info()[2]
    finally:
        args = ()
