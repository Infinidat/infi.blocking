import contextlib
import logging
import os
import pickle
import sys
import time
import unittest
from multiprocessing import AuthenticationError

import gevent

from infi.blocking import (
    blocking_context,
    make_blocking,
    server_context,
    tempdir_context,
    worker_context,
    Timeout,
)
from infi.blocking.gevent_rpc import Client as GeventClient
from infi.blocking.rpc import ChildServerMixin
from infi.blocking.transport import Client, RemoteCallError, Server
from infi.blocking.worker import Worker


def hello_world():
    return 'hello world'


def echo(value):
    return value


def fail():
    raise RuntimeError("epic fail")


def sleep(n):
    time.sleep(n)


def suicide():
    os.kill(os.getpid(), 9)


def log_exception():
    try:
        raise NotImplementedError()
    except Exception:
        logging.getLogger(__name__).exception("what")


def nested(level, gevent_friendly):
    if level:
        return make_blocking(nested, gevent_friendly=gevent_friendly)(level-1, gevent_friendly)
    return gevent_friendly


WORKER_GEVENT_PATCH = dict(subprocess=False, os=False, signal=False)


def run_nested_worker_after_gevent_patch():
    return make_blocking(echo, gevent_friendly=True)("nested")


def gevent_is_patched():
    from gevent.monkey import is_module_patched
    return is_module_patched("socket") and is_module_patched("threading")


def run_gevent_subprocess():
    from gevent import subprocess

    process = subprocess.Popen(
        [sys.executable, "-c", "print('child-ok')"],
        stdout=subprocess.PIPE,
    )
    stdout, _ = process.communicate()
    return process.returncode, stdout.strip()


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

    def test_worker_patches_gevent_before_accepting_calls(self):
        with server_context(gevent_friendly=True) as server:
            with tempdir_context() as tempdir:
                with worker_context(
                    server,
                    tempdir,
                    gevent_friendly=True,
                    patch_gevent=WORKER_GEVENT_PATCH,
                ) as worker:
                    self.assertTrue(worker.run(gevent_is_patched))
                    self.assertEqual(worker.run(echo, args=("value",)), "value")

    def test_worker_starts_from_a_gevent_monkey_patched_process(self):
        with server_context(gevent_friendly=True) as server:
            with tempdir_context() as tempdir:
                with worker_context(
                    server,
                    tempdir,
                    gevent_friendly=True,
                    patch_gevent=WORKER_GEVENT_PATCH,
                ) as worker:
                    self.assertEqual(
                        worker.run(run_nested_worker_after_gevent_patch, timeout=15),
                        "nested",
                    )

    @unittest.skipIf(os.name == "nt", "gevent child watchers are Unix-specific")
    def test_gevent_subprocess_uses_the_worker_default_loop(self):
        with server_context(gevent_friendly=True) as server:
            with tempdir_context() as tempdir:
                with worker_context(
                    server,
                    tempdir,
                    gevent_friendly=True,
                    patch_gevent=WORKER_GEVENT_PATCH,
                ) as worker:
                    self.assertEqual(
                        worker.run(run_gevent_subprocess, timeout=15),
                        (0, b"child-ok"),
                    )


class SecretLoggingTestCase(unittest.TestCase):
    def test_worker_does_not_log_call_arguments(self):
        secret = "credentials-store-pin"
        worker = Worker.__new__(Worker)
        worker._id = "test-worker"
        worker.timeout_exceptions = ()

        class Child(object):
            def call(self, method, *args):
                return pickle.dumps(
                    {"code": "success", "result": None},
                    protocol=pickle.HIGHEST_PROTOCOL,
                )

        @contextlib.contextmanager
        def client_context(timeout):
            yield Child()

        worker.client_context = client_context

        with self.assertLogs("infi.blocking.worker", level="DEBUG") as captured:
            worker.run(echo, args=(secret,))

        self.assertNotIn(secret, "\n".join(captured.output))

    def test_child_rpc_does_not_log_call_arguments_or_results(self):
        secret = "credentials-store-pin"
        server = ChildServerMixin()

        with self.assertLogs("infi.blocking.rpc", level="DEBUG") as captured:
            response = server.run_func(
                pickle.dumps(echo),
                pickle.dumps((secret,)),
                pickle.dumps({}),
            )

        self.assertEqual(pickle.loads(response)["result"], secret)
        self.assertNotIn(secret, "\n".join(captured.output))


class EchoServer(Server):
    allowed_methods = frozenset(("echo", "slow_echo"))

    def echo(self, value):
        return value

    def slow_echo(self, value, delay):
        time.sleep(delay)
        return value


class TransportTestCase(unittest.TestCase):
    def setUp(self):
        self.server = EchoServer()
        self.server.start()

    def tearDown(self):
        self.server.ensure_stopped(timeout=1)

    def test_authenticated_call(self):
        client = Client(self.server.get_port(), self.server.get_authkey(), timeout=1)
        self.assertEqual(client.call("echo", {"value": 42}), {"value": 42})

    def test_rejects_an_invalid_authkey(self):
        client = Client(self.server.get_port(), os.urandom(32), timeout=1)
        with self.assertLogs("infi.blocking.transport", level="WARNING"):
            with self.assertRaises(AuthenticationError):
                client.call("echo", "value")

    def test_rejects_a_method_that_is_not_explicitly_allowed(self):
        client = Client(self.server.get_port(), self.server.get_authkey(), timeout=1)
        with self.assertLogs("infi.blocking.transport", level="ERROR"):
            with self.assertRaises(RemoteCallError):
                client.call("get_authkey")

    def test_gevent_client_yields_while_waiting_for_a_response(self):
        heartbeat = []
        gevent.spawn_later(0.02, heartbeat.append, True)
        client = GeventClient(self.server.get_port(), self.server.get_authkey(), timeout=1)

        self.assertEqual(client.call("slow_echo", "value", 0.1), "value")
        self.assertEqual(heartbeat, [True])
