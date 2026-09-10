import logging
import sys
import threading


logger = logging.getLogger(__name__)


class GeventCompatibilityError(RuntimeError):
    """The selected background runner is incompatible with gevent patching."""


def validate_thread_transport():
    # Inspect the live patch state, not an import-time snapshot. Do not import
    # the optional gevent dependency just to validate the standard transport.
    monkey = sys.modules.get("gevent.monkey")
    if monkey is not None and (
        monkey.is_module_patched("threading")
        or monkey.is_module_patched("_thread")
    ):
        raise GeventCompatibilityError(
            "The standard RPC transport cannot start background threads after "
            "gevent has monkey-patched threading in this process. "
            "Use gevent_friendly=True for both server_context() and worker_context(). "
            "The patch_gevent argument only configures the child process."
        )


class GeventHubDispatcher(object):
    """Run callbacks on the owning hub without using gevent locks across threads."""

    def __init__(self):
        import gevent
        from gevent.monkey import get_original

        self._hub = gevent.get_hub()
        self._spawn = gevent.spawn
        self._get_ident = get_original("_thread", "get_ident")
        self._allocate_lock = get_original("_thread", "allocate_lock")
        self._owner_ident = self._get_ident()

    def call(self, target, *args, **kwargs):
        if self._get_ident() == self._owner_ident:
            return target(*args, **kwargs)

        # Only a native I/O thread waits on this lock. The owning greenlet
        # releases it after completing the callback, including on failure.
        completed = self._allocate_lock()
        completed.acquire()
        outcome = []

        def invoke():
            try:
                outcome.append((True, target(*args, **kwargs), None))
            except BaseException as error:
                outcome.append((False, error, sys.exc_info()[2]))
            finally:
                completed.release()

        # The loop callback only spawns a greenlet: logging handlers may yield
        # and must not execute inside the hub's non-switchable callback itself.
        self._hub.loop.run_callback_threadsafe(self._spawn, invoke)
        with completed:
            succeeded, result, traceback = outcome[0]
        if not succeeded:
            raise result.with_traceback(traceback)
        return result


class GeventThreadPoolRunner(object):
    """Run one task on a native thread managed by gevent."""

    def __init__(self, target, args=(), name=None):
        from gevent.threadpool import ThreadPool

        self._target = target
        self._args = tuple(args)
        self._name = name or "infi-blocking-gevent-thread"
        # These tasks are long-lived, so do not consume the application's
        # shared hub thread pool. The native worker exits as soon as it is idle.
        self._pool = ThreadPool(1, idle_task_timeout=0)
        self._result = None
        self._dispatcher = GeventHubDispatcher()

    def _run(self):
        try:
            self._target(*self._args)
        except BaseException as error:
            self._dispatcher.call(
                logger.error,
                "background thread %s failed with %s",
                self._name,
                "{}.{}".format(error.__class__.__module__, error.__class__.__name__),
                exc_info=False,
            )

    def start(self):
        if self._result is not None:
            raise RuntimeError("background task has already been started")
        self._result = self._pool.spawn(self._run)

    def join(self, timeout=None):
        if self._result is None:
            raise RuntimeError("cannot join background task before it is started")
        self._result.wait(timeout=timeout)

    def is_alive(self):
        return self._result is not None and not self._result.ready()


def make_thread_runner(target, args=(), name=None):
    validate_thread_transport()
    return threading.Thread(
        target=target,
        args=tuple(args),
        name=name or "infi-blocking-thread",
        daemon=True,
    )


def make_gevent_thread_pool_runner(target, args=(), name=None):
    return GeventThreadPoolRunner(target, args=args, name=name)
