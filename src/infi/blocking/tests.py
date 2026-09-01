import unittest
import logging
import time
import os
import sys
import contextlib

from infi.blocking import make_blocking, Timeout

def hello_world():
    return 'hello world'

def fail():
    raise RuntimeError("epic fail")

def sleep(n):
    time.sleep(n)

def suicide():
    os.kill(os.getpid(), 9)

def log_exception():
    try:
        raise NotImplementedError()
    except:
        logging.getLogger(__name__).exception("what")

def nested(level, gevent_friendly):
    if level:
        return make_blocking(nested, gevent_friendly=gevent_friendly)(level-1, gevent_friendly)
    return gevent_friendly

class MyObject(object):
    def test(self):
        assert self.attribute == 'yes'


class Mixin(object):
    def test_hello_world(self):
        func = make_blocking(hello_world, gevent_friendly=self.gevent_friendly)
        result = func()
        assert result == 'hello world'

    def test_exception(self):
        func = make_blocking(fail, gevent_friendly=self.gevent_friendly)
        with self.assertRaises(RuntimeError):
            func()


    def test_timeout(self):
        func = make_blocking(sleep, timeout=0.1, gevent_friendly=self.gevent_friendly)
        with self.assertRaises(Timeout):
            func(10)

    def test_worker_died(self):
        func = make_blocking(suicide, timeout=1, gevent_friendly=self.gevent_friendly)
        with self.assertRaises(Timeout):
            func()

    def test_instancemethod(self):
        instance = MyObject()
        instance.attribute = 'yes'
        func = make_blocking(instance.test, timeout=1, gevent_friendly=self.gevent_friendly)
        func()

    def test_log_exception(self):
        make_blocking(log_exception, gevent_friendly=self.gevent_friendly)()

    def test_nested(self):
        func = make_blocking(nested, gevent_friendly=self.gevent_friendly)
        self.assertEqual(func(5, self.gevent_friendly), self.gevent_friendly)


class TestCase(unittest.TestCase, Mixin):
    gevent_friendly = False


class GeventTestCase(unittest.TestCase, Mixin):
    gevent_friendly = True


@contextlib.contextmanager
def mprpc_hidden():
    """Make `import mprpc` fail, so the fallback in get_rpc() runs.

    A None entry in sys.modules makes the import raise ImportError. The gevent transport must
    also leave sys.modules and the parent package. `from infi.blocking import gevent_rpc` reads
    the attribute on the parent package first, so a stale attribute hides an absent mprpc and
    the test passes for the wrong reason.
    """
    import infi.blocking
    saved = dict((name, sys.modules.get(name))
                 for name in ('mprpc', 'infi.blocking.gevent_rpc'))
    saved_attribute = getattr(infi.blocking, 'gevent_rpc', None)
    sys.modules.pop('infi.blocking.gevent_rpc', None)
    if saved_attribute is not None:
        delattr(infi.blocking, 'gevent_rpc')
    sys.modules['mprpc'] = None
    try:
        yield
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
        if saved_attribute is not None:
            setattr(infi.blocking, 'gevent_rpc', saved_attribute)


@contextlib.contextmanager
def captured_warnings(logger_name='infi.blocking.worker_process'):
    """Collect the WARNING records that one logger emits inside the block."""
    records = []

    class Collector(logging.Handler):
        def emit(self, record):
            records.append(record)

    logger = logging.getLogger(logger_name)
    handler = Collector(level=logging.WARNING)
    saved_level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved_level)


class FakeServer(object):
    """Enough of a server for Worker.__init__. It never starts a process."""

    def get_port(self):
        return 0


class TransportSelectionTestCase(unittest.TestCase):
    """The dev tree always installs mprpc, so these tests remove it on purpose."""

    def test_falls_back_to_thread_transport_when_mprpc_is_absent(self):
        from infi.blocking import rpc
        from infi.blocking.worker_process import get_rpc
        with mprpc_hidden():
            with captured_warnings() as warnings_logged:
                transport = get_rpc(True)
        self.assertIs(transport, rpc)
        self.assertFalse(transport.GEVENT_FRIENDLY)
        self.assertEqual(len(warnings_logged), 1)
        self.assertIn('gevent_rpc', warnings_logged[0].getMessage())

    def test_thread_transport_does_not_warn(self):
        from infi.blocking import rpc
        from infi.blocking.worker_process import get_rpc
        with mprpc_hidden():
            with captured_warnings() as warnings_logged:
                transport = get_rpc(False)
        self.assertIs(transport, rpc)
        self.assertEqual(warnings_logged, [])

    def test_gevent_transport_wins_when_mprpc_is_present(self):
        try:
            from infi.blocking import gevent_rpc
        except ImportError:
            raise unittest.SkipTest("mprpc is not installed")
        from infi.blocking.worker_process import get_rpc
        with captured_warnings() as warnings_logged:
            transport = get_rpc(True)
        self.assertIs(transport, gevent_rpc)
        self.assertTrue(transport.GEVENT_FRIENDLY)
        self.assertEqual(warnings_logged, [])

    def test_thread_transport_reports_the_same_errors_as_a_timeout(self):
        # why: the thread transport used to be unreachable, so its narrower timeout tuple never
        # showed. It is the default now, and a caller that catches Timeout must keep working.
        import socket
        from infi.blocking import rpc
        for exception_class in (socket.timeout, IOError):
            self.assertTrue(issubclass(exception_class, rpc.timeout_exceptions),
                            "%s does not become a Timeout" % exception_class.__name__)

    def test_worker_records_the_transport_it_resolved(self):
        # why: the child calls get_rpc() again in a fresh interpreter. If the parent falls back
        # and still tells the child True, the two ends speak different protocols.
        from infi.blocking.worker import Worker
        with mprpc_hidden():
            worker = Worker(FakeServer(), '/tmp', gevent_friendly=True)
        self.assertFalse(worker.gevent_friendly)


class PatchGeventTestCase(unittest.TestCase):
    def test_worker_patches_gevent_on_its_main_thread(self):
        try:
            import gevent  # noqa
        except ImportError:
            raise unittest.SkipTest("gevent is not installed")
        from infi.blocking import server_context, tempdir_context, worker_context
        patch_kwargs = dict(subprocess=False, os=False, signal=False)
        with server_context() as server:
            with tempdir_context() as tempdir:
                with worker_context(server, tempdir, patch_gevent=patch_kwargs) as worker:
                    self.assertEqual(worker.run(hello_world, (), {}, timeout=60), 'hello world')
