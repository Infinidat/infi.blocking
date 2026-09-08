import logging
import threading


logger = logging.getLogger(__name__)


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

    def _run(self):
        try:
            self._target(*self._args)
        except BaseException:
            logger.exception("uncaught exception in background thread %s", self._name)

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
    return threading.Thread(
        target=target,
        args=tuple(args),
        name=name or "infi-blocking-thread",
        daemon=True,
    )


def make_gevent_thread_pool_runner(target, args=(), name=None):
    return GeventThreadPoolRunner(target, args=args, name=name)
