import contextlib
import io
import logging
import os
import pickle
import signal
import socket
import stat
import struct
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from unittest import mock

import gevent

from infi.blocking import (
    blocking_context,
    can_use_gevent_rpc,
    make_blocking,
    server_context,
    tempdir_context,
    worker_context,
    Timeout,
)
from infi.blocking.gevent_rpc import Client as GeventClient
from infi.blocking.rpc import ChildServerMixin
from infi.blocking.transport import (
    Client,
    RemoteCallError,
    Server,
    TransportAuthenticationError,
    TransportAuthenticationTimeout,
    TransportError,
    TransportTimeout,
)
from infi.blocking.worker import LoggingHandler, Worker, WorkerStartError
from infi.blocking import transport


def hello_world():
    return 'hello world'


def echo(value):
    return value


def fail():
    raise RuntimeError("epic fail")


def fail_with_value(value):
    raise RuntimeError("expected failure")


def return_unpicklable_result(value):
    return lambda: value


class UnpicklableArgument:
    def __init__(self, value):
        self.value = value

    def __reduce__(self):
        payload = self.value
        raise ValueError("serialization failed") from RuntimeError("original failure")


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


def spawn_grandchild_holding_standard_streams(delay):
    process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep({!r})".format(delay)],
    )
    return process.pid


def write_value_to_stdout(value):
    print(value)


def inspect_standard_input():
    return {
        "closed": sys.stdin.closed,
        "isatty": sys.stdin.isatty(),
        "fileno": sys.stdin.fileno(),
        "original_stdin": sys.stdin is sys.__stdin__,
        "text": sys.stdin.read(),
        "binary": sys.stdin.buffer.read(),
        "descriptor": os.read(0, 1),
    }


def log_many_records(count):
    for index in range(count):
        logging.getLogger(__name__).warning("burst record %s", index)
    return count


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
    def _assert_exception_frames_are_clean(self, error, secret):
        # Emulate a locals-dumping formatter, including suppressed contexts.
        # Exclude this test's own frame, which deliberately retains the marker.
        pending, seen = [error], set()
        while pending:
            current = pending.pop()
            if id(current) in seen:
                continue
            seen.add(id(current))
            traceback = current.__traceback__
            while traceback is not None:
                filename = traceback.tb_frame.f_code.co_filename.replace("\\", "/")
                if filename != __file__.replace("\\", "/"):
                    self.assertNotIn(secret, repr(traceback.tb_frame.f_locals), filename)
                traceback = traceback.tb_next
            pending.extend(linked for linked in (current.__cause__, current.__context__) if linked is not None)

    def test_unpicklable_result_does_not_expose_rpc_arguments_in_tracebacks(self):
        for gevent_friendly in (False, True):
            with self.subTest(gevent_friendly=gevent_friendly):
                secret = "result-serialization-secret-1234"
                try:
                    make_blocking(return_unpicklable_result, gevent_friendly=gevent_friendly)(secret)
                except RemoteCallError as error:
                    self._assert_exception_frames_are_clean(error, secret)
                    self.assertIn("pickle", str(error).lower())
                else:
                    self.fail("the result must fail serialization")

    def test_request_serialization_failure_clears_transport_exception_chains(self):
        server = EchoServer()
        server.start()
        try:
            for client_class in (Client, GeventClient):
                with self.subTest(client=client_class):
                    client = client_class(server.get_port(), server.get_authkey(), timeout=1)
                    try:
                        client.call("echo", (
                            "request-serialization-secret",
                            UnpicklableArgument("serializer payload"),
                        ))
                    except ValueError as error:
                        self._assert_exception_frames_are_clean(error, "request-serialization-secret")
                        self.assertIsInstance(error.__cause__, RuntimeError)
                        self.assertEqual(str(error), "serialization failed")
                        self.assertIsNone(client._connection)
                    else:
                        self.fail("the request must fail serialization")
                    finally:
                        client.close()
        finally:
            server.ensure_stopped(timeout=1)

    def test_connection_failure_clears_transport_arguments_and_oserror_frames(self):
        def fail_to_connect(*args, **kwargs):
            raise OSError("test connection failure")

        for client_class in (Client, GeventClient):
            with self.subTest(client=client_class):
                client = client_class(1, b"unused", timeout=1)
                with mock.patch("infi.blocking.transport._connect", side_effect=fail_to_connect):
                    try:
                        client.call("echo", "connection-failure-secret")
                    except transport.TransportClosed as error:
                        self._assert_exception_frames_are_clean(error, "connection-failure-secret")
                        self.assertIsInstance(error.__cause__, OSError)
                    else:
                        self.fail("the connection must fail")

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

    def test_failure_logging_does_not_format_payload_frame_locals(self):
        secret = "credentials-store-PIN-1234"
        server = ChildServerMixin()

        with capture_logger_with_frame_locals("infi.blocking.rpc") as output:
            response = server.run_func(
                pickle.dumps(fail_with_value),
                pickle.dumps((secret,)),
                pickle.dumps({}),
            )

        self.assertEqual(pickle.loads(response)["code"], "error")
        self.assertNotIn(secret, output.getvalue())

    def test_transport_failure_does_not_format_payload_frame_locals(self):
        secret = "credentials-store-PIN-1234"
        server = FailingServer()
        server.start()
        client = Client(server.get_port(), server.get_authkey(), timeout=1)
        try:
            with capture_logger_with_frame_locals("infi.blocking.transport") as output:
                with self.assertRaises(RemoteCallError):
                    client.call("fail", secret)
            self.assertNotIn(secret, output.getvalue())
        finally:
            client.close()
            server.ensure_stopped(timeout=1)

    def test_worker_stdout_is_not_copied_to_debug_log(self):
        secret = "credentials-store-PIN-1234"
        with self.assertLogs("infi.blocking.worker", level="DEBUG") as captured:
            make_blocking(write_value_to_stdout, gevent_friendly=False)(secret)
        self.assertNotIn(secret, "\n".join(captured.output))

    def test_propagated_failure_clears_payload_from_internal_frame_locals(self):
        secret = "credentials-store-PIN-1234"
        try:
            make_blocking(fail_with_value, gevent_friendly=False)(secret)
        except RuntimeError as error:
            traceback = error.__traceback__
        else:
            self.fail("the worker call did not raise")

        while traceback is not None:
            filename = traceback.tb_frame.f_code.co_filename.replace("\\", "/")
            if "/infi/blocking/" in filename and not filename.endswith("/tests.py"):
                self.assertNotIn(secret, repr(traceback.tb_frame.f_locals))
            traceback = traceback.tb_next


class FrameLocalsFormatter(logging.Formatter):
    def formatException(self, exc_info):
        frames = []
        traceback = exc_info[2]
        while traceback is not None:
            frames.append(repr(traceback.tb_frame.f_locals))
            traceback = traceback.tb_next
        return "\n".join(frames)


@contextlib.contextmanager
def capture_logger_with_frame_locals(logger_name):
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(FrameLocalsFormatter("%(levelname)s:%(name)s:%(message)s"))
    logger = logging.getLogger(logger_name)
    saved_level = logger.level
    saved_propagate = logger.propagate
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        yield output
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        logger.propagate = saved_propagate
        handler.close()


@contextlib.contextmanager
def capture_log_execution(logger_name):
    from gevent.monkey import get_original

    native_get_ident = get_original("_thread", "get_ident")
    executions = []

    class YieldingHandler(logging.Handler):
        def emit(self, record):
            executions.append((
                native_get_ident(),
                gevent.getcurrent() is gevent.get_hub(),
                record.getMessage(),
            ))
            # A real application handler may yield, for example while forwarding
            # the record to its own parent worker. It cannot run in a hub callback.
            gevent.sleep(0)

    logger = logging.getLogger(logger_name)
    saved_level, saved_propagate = logger.level, logger.propagate
    handler = YieldingHandler()
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(handler)
    try:
        yield executions
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        logger.propagate = saved_propagate
        handler.close()


class EchoServer(Server):
    allowed_methods = frozenset(("echo", "slow_echo"))

    def echo(self, value):
        return value

    def slow_echo(self, value, delay):
        time.sleep(delay)
        return value


class FailingServer(Server):
    allowed_methods = frozenset(("fail",))

    def fail(self, value):
        raise RuntimeError("expected transport failure")


@contextlib.contextmanager
def raw_transport_peer(handler):
    """A bounded native peer for malformed/slow network traffic tests."""
    listener = transport._BlockingSocketListener()
    authkey = os.urandom(32)
    finished = threading.Event()
    errors = []

    def serve():
        try:
            with listener.accept(stopped=finished.is_set) as connection:
                connection.stopped = finished.is_set
                with connection.io_deadline(transport._deadline(3)):
                    handler(connection, authkey, finished)
        except (EOFError, OSError, TransportError):
            # The tested client may close the connection on timeout.
            pass
        except BaseException as error:
            errors.append(error)
        finally:
            listener.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.get_address()[1], authkey
    finally:
        finished.set()
        thread.join(timeout=4)
        if thread.is_alive():
            raise AssertionError("test peer did not stop")
        if errors:
            raise errors[0]


class TransportDeadlineTestCase(unittest.TestCase):
    def test_timeout_exception_chains_do_not_keep_payload_frame_locals(self):
        def peer(connection, authkey, finished):
            transport._authenticate_server(connection, authkey)
            connection.recv()
            connection._send(struct.pack("!i", 32) + b"x")
            finished.wait(3)

        for client_class in (Client, GeventClient):
            with self.subTest(client=client_class):
                with raw_transport_peer(peer) as (port, authkey):
                    client = client_class(port, authkey, timeout=0.15)
                    try:
                        client.call("echo", "timeout-payload-secret")
                    except TransportTimeout as error:
                        SecretLoggingTestCase()._assert_exception_frames_are_clean(
                            error, "timeout-payload-secret",
                        )
                    else:
                        self.fail("the partial response must time out")

    def test_authentication_times_out_on_partial_headers_and_bodies(self):
        for prefix in (b"\0", struct.pack("!i", 32) + b"x"):
            for client_class in (Client, GeventClient):
                with self.subTest(prefix=prefix, client=client_class):
                    def peer(connection, authkey, finished):
                        connection._send(prefix)
                        finished.wait(3)

                    with raw_transport_peer(peer) as (port, authkey):
                        client = client_class(port, authkey, timeout=0.15)
                        started = time.monotonic()
                        with self.assertRaises(TransportAuthenticationTimeout):
                            client.call("echo", "value")
                        self.assertLess(time.monotonic() - started, 1)
                        self.assertIsNone(client._connection)

    def test_rpc_response_times_out_on_partial_headers_and_bodies(self):
        for prefix in (b"\0", struct.pack("!i", 32) + b"x"):
            for client_class in (Client, GeventClient):
                with self.subTest(prefix=prefix, client=client_class):
                    def peer(connection, authkey, finished):
                        transport._authenticate_server(connection, authkey)
                        connection.recv()
                        connection._send(prefix)
                        finished.wait(3)

                    with raw_transport_peer(peer) as (port, authkey):
                        client = client_class(port, authkey, timeout=0.15)
                        started = time.monotonic()
                        with self.assertRaises(TransportTimeout):
                            client.call("echo", "value")
                        self.assertLess(time.monotonic() - started, 1)
                        self.assertIsNone(client._connection)

    def test_blocked_request_write_obeys_the_call_deadline(self):
        for client_class in (Client, GeventClient):
            with self.subTest(client=client_class):
                def peer(connection, authkey, finished):
                    connection._socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                    transport._authenticate_server(connection, authkey)
                    finished.wait(3)

                with raw_transport_peer(peer) as (port, authkey):
                    client = client_class(port, authkey, timeout=0.15)
                    connection = client._get_connection(transport._deadline(1))
                    connection._socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                    started = time.monotonic()
                    with self.assertRaises(TransportTimeout):
                        client.call("echo", b"x" * (4 * 1024 * 1024))
                    self.assertLess(time.monotonic() - started, 1)
                    self.assertIsNone(client._connection)

    def test_authentication_and_response_share_one_call_deadline(self):
        for client_class in (Client, GeventClient):
            with self.subTest(client=client_class):
                def peer(connection, authkey, finished):
                    finished.wait(0.25)
                    transport._authenticate_server(connection, authkey)
                    connection.recv()
                    finished.wait(0.25)
                    connection.send(("ok", "late response"))

                with raw_transport_peer(peer) as (port, authkey):
                    client = client_class(port, authkey, timeout=0.4)
                    with self.assertRaises(TransportTimeout):
                        client.call("echo", "value")

    def test_trickled_bytes_do_not_restart_the_authentication_deadline(self):
        def peer(connection, authkey, finished):
            challenge = transport._AUTH_PREFIX + os.urandom(32)
            for byte in struct.pack("!i", len(challenge)) + challenge:
                connection._send(bytes([byte]))
                if finished.wait(0.03):
                    return

        with raw_transport_peer(peer) as (port, authkey):
            client = Client(port, authkey, timeout=0.15)
            started = time.monotonic()
            with self.assertRaises(TransportAuthenticationTimeout):
                client.call("echo", "value")
            self.assertLess(time.monotonic() - started, 1)

    def test_server_rejects_partial_authentication_then_accepts_a_valid_client(self):
        authenticate = transport._authenticate_server
        for prefix in (b"\0", struct.pack("!i", 64) + b"x"):
            with self.subTest(prefix=prefix):
                with mock.patch(
                    "infi.blocking.transport._authenticate_server",
                    side_effect=lambda connection, key: authenticate(connection, key, timeout=0.15),
                ):
                    server = EchoServer()
                    server.start()
                    stalled = transport._connect(server.get_port(), transport._deadline(1))
                    client = Client(server.get_port(), server.get_authkey(), timeout=1)
                    try:
                        with self.assertLogs("infi.blocking.transport", level="WARNING"):
                            with stalled.io_deadline(transport._deadline(1)):
                                stalled.recv_bytes()
                                stalled._send(prefix)
                            self.assertEqual(client.call("echo", "healthy"), "healthy")
                        with stalled.io_deadline(transport._deadline(1)):
                            with self.assertRaises((EOFError, OSError)):
                                stalled.recv_bytes()
                    finally:
                        stalled.close()
                        client.close()
                        server.ensure_stopped(timeout=1)

    def test_select_fallback_also_enforces_partial_frame_deadlines(self):
        # Exercise the Windows I/O waiting strategy even on Unix test hosts.
        with mock.patch("infi.blocking.transport._ORIGINAL_POLL", None):
            self.test_authentication_times_out_on_partial_headers_and_bodies()
            self.test_blocked_request_write_obeys_the_call_deadline()


class ServerShutdownTestCase(unittest.TestCase):
    def _servers(self):
        from infi.blocking.gevent_rpc import _ParentServerMixin

        class GeventEchoServer(_ParentServerMixin, EchoServer):
            pass

        return ((EchoServer, Client), (GeventEchoServer, GeventClient))

    def test_stop_interrupts_an_idle_persistent_connection(self):
        for server_class, client_class in self._servers():
            with self.subTest(server=server_class):
                server = server_class()
                server.start()
                client = client_class(server.get_port(), server.get_authkey(), timeout=1)
                try:
                    self.assertEqual(client.call("echo", "value"), "value")
                    server.ensure_stopped(timeout=1)
                    self.assertFalse(server._thread.is_alive())
                    self.assertEqual(server._listener._socket.fileno(), -1)
                    server.ensure_stopped(timeout=1)
                finally:
                    client.close()
                    server.ensure_stopped(timeout=1)

    def test_stop_interrupts_partial_authentication_and_rpc_requests(self):
        for server_class, client_class in self._servers():
            for authenticated in (False, True):
                for prefix in (b"\0", struct.pack("!i", 64) + b"x"):
                    with self.subTest(server=server_class, authenticated=authenticated, prefix=prefix):
                        server = server_class()
                        server.start()
                        connection = transport._connect(server.get_port(), transport._deadline(1))
                        try:
                            if authenticated:
                                transport._authenticate_client(connection, server.get_authkey(), timeout=1)
                            else:
                                with connection.io_deadline(transport._deadline(1)):
                                    connection.recv_bytes()
                            connection._send(prefix)
                            server.ensure_stopped(timeout=1)
                            self.assertFalse(server._thread.is_alive())
                        finally:
                            connection.close()
                            server.ensure_stopped(timeout=1)

    def test_stop_interrupts_a_blocked_response_write(self):
        for server_class, client_class in self._servers():
            with self.subTest(server=server_class):
                server = server_class()
                server.start()
                connection = transport._connect(server.get_port(), transport._deadline(1))
                try:
                    connection._socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                    transport._authenticate_client(connection, server.get_authkey(), timeout=1)

                    def start_large_response():
                        with connection.io_deadline(transport._deadline(3)):
                            connection.send(("echo", (b"x" * (4 * 1024 * 1024),)))
                            # The response has started, but this client will not drain it.
                            return connection._recv(4).getvalue()

                    header = gevent.get_hub().threadpool.apply(start_large_response)
                    self.assertEqual(len(header), 4)
                    server.ensure_stopped(timeout=1)
                    self.assertFalse(server._thread.is_alive())
                finally:
                    connection.close()
                    server.ensure_stopped(timeout=1)

    def test_select_fallback_also_interrupts_server_waits(self):
        with mock.patch("infi.blocking.transport._ORIGINAL_POLL", None):
            self.test_stop_interrupts_an_idle_persistent_connection()
            self.test_stop_interrupts_partial_authentication_and_rpc_requests()

    def test_running_callback_reports_timeout_and_can_be_joined_after_it_finishes(self):
        entered, release = threading.Event(), threading.Event()

        class WaitingServer(EchoServer):
            def echo(self, value):
                entered.set()
                release.wait(3)
                return value

        server = WaitingServer()
        server.start()
        connection = transport._connect(server.get_port(), transport._deadline(1))
        try:
            transport._authenticate_client(connection, server.get_authkey(), timeout=1)
            with connection.io_deadline(transport._deadline(1)):
                connection.send(("echo", ("value",)))
            self.assertTrue(entered.wait(1))
            started = time.monotonic()
            with self.assertRaises(TransportTimeout):
                server.ensure_stopped(timeout=0.05)
            self.assertLess(time.monotonic() - started, 1)
        finally:
            release.set()
            connection.close()
            server.ensure_stopped(timeout=1)
        self.assertFalse(server._thread.is_alive())


class TransportTestCase(unittest.TestCase):
    def setUp(self):
        self.server = EchoServer()
        self.server.start()

    def tearDown(self):
        self.server.ensure_stopped(timeout=1)

    def test_authenticated_call(self):
        client = Client(self.server.get_port(), self.server.get_authkey(), timeout=1)
        try:
            self.assertEqual(client.call("echo", {"value": 42}), {"value": 42})
        finally:
            client.close()

    def test_rejects_an_invalid_authkey(self):
        with self.assertLogs("infi.blocking.transport", level="WARNING") as captured:
            with contextlib.closing(Client(self.server.get_port(), os.urandom(32), timeout=1)) as client:
                with self.assertRaises(TransportAuthenticationError):
                    client.call("echo", "value")

            # The server closes the connection before logging its rejection.
            # Keep capturing until it handles the next request sequentially.
            with contextlib.closing(Client(
                self.server.get_port(), self.server.get_authkey(), timeout=1,
            )) as client:
                self.assertEqual(client.call("echo", "after rejection"), "after rejection")
        self.assertIn("client authentication failed", "\n".join(captured.output))

    def test_invalid_authkey_check_waits_for_a_delayed_warning(self):
        warning_entered = threading.Event()
        release_warning = threading.Event()
        original_log = self.server._log
        original_call = Client.call

        def delayed_log(level, *args, **kwargs):
            if level == logging.WARNING:
                warning_entered.set()
                release_warning.wait(3)
            return original_log(level, *args, **kwargs)

        def release_on_valid_call(client, *args, **kwargs):
            if client._authkey == self.server.get_authkey():
                self.assertTrue(warning_entered.wait(1), "the rejection warning was not reached")
                release_warning.set()
            return original_call(client, *args, **kwargs)

        with mock.patch.object(self.server, "_log", side_effect=delayed_log):
            with mock.patch.object(Client, "call", new=release_on_valid_call):
                try:
                    # Hold the warning until the original client has observed
                    # the error and the test starts its authenticated probe.
                    self.test_rejects_an_invalid_authkey()
                    self.assertTrue(warning_entered.is_set())
                    self.assertTrue(release_warning.is_set())
                finally:
                    release_warning.set()

    def test_authentication_exceptions_belong_to_the_transport_hierarchy(self):
        self.assertTrue(issubclass(TransportAuthenticationError, TransportError))
        self.assertTrue(issubclass(TransportAuthenticationTimeout, TransportTimeout))

    def test_rejects_a_method_that_is_not_explicitly_allowed(self):
        client = Client(self.server.get_port(), self.server.get_authkey(), timeout=1)
        try:
            with self.assertLogs("infi.blocking.transport", level="ERROR"):
                with self.assertRaises(RemoteCallError):
                    client.call("get_authkey")
        finally:
            client.close()

    def test_client_reuses_one_authenticated_connection(self):
        client = Client(self.server.get_port(), self.server.get_authkey(), timeout=1)
        try:
            with mock.patch(
                "infi.blocking.transport._authenticate_client",
                wraps=__import__(
                    "infi.blocking.transport",
                    fromlist=["_authenticate_client"],
                )._authenticate_client,
            ) as authenticate:
                self.assertEqual(client.call("echo", "first"), "first")
                self.assertEqual(client.call("echo", "second"), "second")
            self.assertEqual(authenticate.call_count, 1)
        finally:
            client.close()

    def test_gevent_client_yields_while_waiting_for_a_response(self):
        heartbeat = []
        gevent.spawn_later(0.02, heartbeat.append, True)
        client = GeventClient(self.server.get_port(), self.server.get_authkey(), timeout=1)

        self.assertEqual(client.call("slow_echo", "value", 0.1), "value")
        self.assertEqual(heartbeat, [True])
        client.close()

    def test_gevent_client_serializes_concurrent_use_of_one_connection(self):
        active, maximum = 0, 0

        def observe(client, method, args, deadline):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            try:
                time.sleep(0.02)
                return args[0]
            finally:
                active -= 1

        client = GeventClient(self.server.get_port(), self.server.get_authkey(), timeout=1)
        with mock.patch.object(Client, "_call", observe):
            jobs = [gevent.spawn(client.call, "echo", index) for index in range(4)]
            gevent.joinall(jobs, timeout=2, raise_error=True)
        self.assertTrue(all(job.ready() for job in jobs))
        self.assertEqual([job.value for job in jobs], list(range(4)))
        self.assertEqual(maximum, 1)

    def test_concurrent_gevent_calls_return_the_matching_response(self):
        client = GeventClient(self.server.get_port(), self.server.get_authkey(), timeout=2)
        try:
            values = [(index, b"x" * 65536) for index in range(8)]
            jobs = [gevent.spawn(client.call, "slow_echo", value, 0.01) for value in values]
            gevent.joinall(jobs, timeout=3, raise_error=True)
            self.assertTrue(all(job.ready() for job in jobs))
            self.assertEqual([job.value for job in jobs], values)
        finally:
            client.close()

    def test_timed_out_lock_wait_does_not_close_the_active_connection(self):
        client = GeventClient(self.server.get_port(), self.server.get_authkey(), timeout=0.1)
        client._get_connection(transport._deadline(1))
        connection = client._connection
        client._call_lock.acquire()
        try:
            with self.assertRaises(TransportTimeout):
                client.call("echo", "queued")
            self.assertIs(client._connection, connection)
            self.assertFalse(connection.closed)
        finally:
            client._call_lock.release()
        try:
            self.assertEqual(client.call("echo", "ready"), "ready")
        finally:
            client.close()

    def test_cancelled_gevent_caller_keeps_connection_locked_until_io_finishes(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        cancelled = []
        secret = "cancelled-rpc-result-secret"

        def wait_in_native_thread(client, method, args, deadline):
            calls.append(args[0])
            entered.set()
            release.wait(2)
            return args[0]

        client = GeventClient(self.server.get_port(), self.server.get_authkey(), timeout=0.1)

        def call_first():
            try:
                return client.call("echo", secret)
            except BaseException as error:
                cancelled.append(error)
                raise

        with mock.patch.object(Client, "_call", wait_in_native_thread):
            first = gevent.spawn(call_first)
            try:
                with gevent.Timeout(1):
                    while not entered.is_set():
                        gevent.sleep(0.01)
                first.kill(block=True, timeout=1)
                self.assertTrue(first.dead)
                with self.assertRaises(TransportTimeout):
                    client.call("echo", "second")
                self.assertEqual(calls, [secret])
            finally:
                release.set()
                with gevent.Timeout(1):
                    while client._call_lock.locked():
                        gevent.sleep(0.01)
                first.kill()
            self.assertEqual(len(cancelled), 1)
            SecretLoggingTestCase()._assert_exception_frames_are_clean(cancelled[0], secret)
            self.assertEqual(client.call("echo", "ready"), "ready")


class GeventCallbackDispatchTestCase(unittest.TestCase):
    def test_parent_server_logging_runs_on_the_owning_hub(self):
        from gevent.monkey import get_original
        from infi.blocking.gevent_rpc import LoggingServer, Server

        owner_ident = get_original("_thread", "get_ident")()
        record = logging.LogRecord("test.hub_dispatch", logging.INFO, __file__, 1, "forwarded", (), None)
        cases = (
            (Server, "ack", (12345, b"test-key"), "infi.blocking.rpc", False),
            (LoggingServer, "log", (pickle.dumps(record),), "test.hub_dispatch", False),
            (Server, "not_allowed", (), "infi.blocking.transport", True),
        )
        for server_class, method, args, logger_name, fails in cases:
            with self.subTest(method=method):
                with capture_log_execution(logger_name) as executions:
                    server = server_class()
                    server.start()
                    client = GeventClient(server.get_port(), server.get_authkey(), timeout=2)
                    try:
                        if fails:
                            with self.assertRaises(RemoteCallError):
                                client.call(method, *args)
                        else:
                            client.call(method, *args)
                    finally:
                        client.close()
                        server.ensure_stopped(timeout=2)
                self.assertTrue(executions)
                self.assertEqual({ident for ident, _, _ in executions}, {owner_ident})
                self.assertFalse(any(in_hub for _, in_hub, _ in executions))

    def test_background_failure_logging_runs_on_the_owning_hub(self):
        from gevent.monkey import get_original
        from infi.blocking.background import GeventThreadPoolRunner

        owner_ident = get_original("_thread", "get_ident")()
        with capture_log_execution("infi.blocking.background") as executions:
            runner = GeventThreadPoolRunner(fail)
            runner.start()
            runner.join(timeout=2)
            self.assertFalse(runner.is_alive())
        self.assertEqual(len(executions), 1)
        self.assertEqual(executions[0][0], owner_ident)
        self.assertFalse(executions[0][1])

    def test_waiting_for_worker_exit_keeps_the_hub_running(self):
        worker = Worker.__new__(Worker)
        worker.gevent_friendly = True
        worker._process = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.1)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        heartbeat = []
        timer = gevent.spawn_later(0.01, heartbeat.append, True)
        try:
            worker.wait(timeout=2)
            self.assertEqual(heartbeat, [True])
            self.assertEqual(worker.get_exitcode(), 0)
        finally:
            timer.kill()
            if worker._process.poll() is None:
                worker._process.kill()
            worker._process.wait(timeout=2)


class MonkeyPatchedParentTestCase(unittest.TestCase):
    def _run_in_patched_parent(self, body, import_before_patch=False, before_patch="", timeout=90):
        # Patching is process-wide. Keep it out of the test runner and use a
        # native subprocess deadline: a blocked gevent hub cannot time itself out.
        script = (
            "import faulthandler, sys, unittest\n"
            "sys.path = {!r}\n"
            "faulthandler.dump_traceback_later({!r}, exit=True)\n"
        ).format(sys.path, timeout - 5)
        if import_before_patch:
            script += "import infi.blocking\n"
        script += textwrap.dedent(before_patch)
        script += (
            "\nfrom gevent.monkey import patch_all\n"
            "patch_all(subprocess=False, os=False, signal=False)\n"
            "from infi.blocking import GeventCompatibilityError\n"
            "test = unittest.TestCase()\n"
        )
        script += textwrap.dedent(body)
        script += (
            "\nfaulthandler.cancel_dump_traceback_later()\n"
            "print('scenario completed')\n"
        )
        try:
            result = subprocess.run(
                [sys.executable, "-B", "-c", script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
                close_fds=True,
            )
        except subprocess.TimeoutExpired as error:
            self.fail("patched-parent scenario hung: {!r}".format(error.stderr))
        self.assertEqual(
            result.returncode,
            0,
            "stdout:\n{}\nstderr:\n{}".format(result.stdout, result.stderr),
        )
        self.assertIn("scenario completed", result.stdout)

    def test_standard_server_is_rejected_before_allocating_a_listener(self):
        for import_before_patch in (False, True):
            with self.subTest(import_before_patch=import_before_patch):
                self._run_in_patched_parent("""
                    from unittest.mock import patch
                    from infi.blocking import server_context

                    with patch('infi.blocking.transport._BlockingSocketListener') as listener:
                        with test.assertRaisesRegex(GeventCompatibilityError, 'gevent_friendly=True'):
                            with server_context():
                                test.fail('standard server must not start')
                        listener.assert_not_called()
                    """, import_before_patch=import_before_patch)

    def test_standard_worker_is_rejected_even_with_a_gevent_server(self):
        for import_before_patch in (False, True):
            with self.subTest(import_before_patch=import_before_patch):
                self._run_in_patched_parent("""
                    from unittest.mock import patch
                    from infi.blocking import server_context, tempdir_context, worker_context

                    with server_context(gevent_friendly=True) as server:
                        with tempdir_context() as tempdir:
                            with patch('infi.blocking.transport._BlockingSocketListener') as listener:
                                with patch('infi.blocking.worker.Worker.start') as start:
                                    with test.assertRaisesRegex(GeventCompatibilityError, 'patch_gevent'):
                                        with worker_context(
                                            server, tempdir,
                                            patch_gevent=dict(subprocess=False, os=False, signal=False),
                                        ):
                                            test.fail('standard worker must not start')
                                    start.assert_not_called()
                                listener.assert_not_called()
                    """, import_before_patch=import_before_patch)

    def test_server_start_rechecks_patching_and_closes_its_listener(self):
        self._run_in_patched_parent("""
            with test.assertRaisesRegex(GeventCompatibilityError, 'gevent_friendly=True'):
                server.start()
            test.assertIsNone(server._thread)
            test.assertEqual(server._listener._socket.fileno(), -1)
            server.ensure_stopped(timeout=1)
            """, before_patch="""
            from infi.blocking.rpc import Server
            server = Server()
            """)

    def test_gevent_worker_returns_results_and_exceptions_to_a_patched_parent(self):
        for import_before_patch in (False, True):
            with self.subTest(import_before_patch=import_before_patch):
                self._run_in_patched_parent("""
                    from json import JSONDecodeError, loads
                    from platform import system
                    from infi.blocking import server_context, tempdir_context, worker_context

                    def call_in_worker(target, *args):
                        with server_context(gevent_friendly=True) as server:
                            with tempdir_context() as tempdir:
                                with worker_context(
                                    server, tempdir, gevent_friendly=True,
                                    patch_gevent=dict(subprocess=False, os=False, signal=False),
                                ) as worker:
                                    test.assertEqual(worker.run(system, timeout=3), system())
                                    return worker.run(target, args, timeout=3)

                    test.assertEqual(call_in_worker(system), system())
                    # Catch outside the contexts to exercise exception-path shutdown as in HPT.
                    with test.assertRaises(JSONDecodeError) as raised:
                        call_in_worker(loads, 'not json')
                    test.assertIsInstance(raised.exception, ValueError)
                    test.assertEqual(raised.exception.doc, 'not json')
                    test.assertEqual(raised.exception.pos, 0)
                    # A new worker must still be usable after error propagation and cleanup.
                    test.assertEqual(call_in_worker(system), system())
                    """, import_before_patch=import_before_patch)

    def test_nested_workers_with_contended_debug_logging(self):
        self._run_in_patched_parent("""
            import logging
            import gevent
            from gevent.monkey import get_original
            from infi.blocking import server_context, tempdir_context, worker_context
            from infi.blocking.tests import run_nested_worker_after_gevent_patch

            owner_ident = get_original('_thread', 'get_ident')()
            native_get_ident = get_original('_thread', 'get_ident')

            class SlowCapture(logging.Handler):
                def __init__(self):
                    super().__init__()
                    self.messages = []
                    self.foreign_threads = []

                def emit(self, record):
                    if native_get_ident() != owner_ident:
                        self.foreign_threads.append(native_get_ident())
                    self.messages.append(record.getMessage())
                    gevent.sleep(0.002)

            handler = SlowCapture()
            logging.basicConfig(level=logging.DEBUG, handlers=[handler], force=True)
            for attempt in range(5):
                with server_context(gevent_friendly=True) as server:
                    with tempdir_context() as tempdir:
                        with worker_context(
                            server, tempdir, gevent_friendly=True,
                            patch_gevent=dict(subprocess=False, os=False, signal=False),
                        ) as worker:
                            result = worker.run(run_nested_worker_after_gevent_patch, timeout=5)
                            test.assertEqual(result, 'nested')
            test.assertFalse(handler.foreign_threads)
            nested_logs = [message for message in handler.messages if message.count('message from worker') == 2]
            test.assertGreaterEqual(len(nested_logs), 5)
            """, timeout=45)


class WorkerLifecycleTestCase(unittest.TestCase):
    def test_worker_has_usable_standard_input_after_bootstrap(self):
        expected = {
            "closed": False,
            "isatty": False,
            "fileno": 0,
            "original_stdin": True,
            "text": "",
            "binary": b"",
            "descriptor": b"",
        }
        self._check_worker_standard_streams(inspect_standard_input, expected)

    def test_worker_can_unpickle_a_callable_that_inspects_streams_at_import(self):
        from ._test_standard_streams import get_standard_stream_state

        self._check_worker_standard_streams(
            get_standard_stream_state,
            {"stdin": False, "stdout": False, "stderr": False},
        )

    def _check_worker_standard_streams(self, target, expected):
        for gevent_friendly in (False, True):
            for patch_gevent in (None, WORKER_GEVENT_PATCH):
                with self.subTest(gevent_friendly=gevent_friendly, patch_gevent=patch_gevent):
                    with server_context(gevent_friendly=gevent_friendly) as server:
                        with tempdir_context() as tempdir:
                            with worker_context(
                                server,
                                tempdir,
                                gevent_friendly=gevent_friendly,
                                patch_gevent=patch_gevent,
                            ) as worker:
                                self.assertEqual(worker.run(target, timeout=5), expected)
                                # A stream probe must not interfere with subsequent RPC calls.
                                self.assertEqual(worker.run(echo, args=("ready",), timeout=5), "ready")

    def test_worker_does_not_wait_for_an_orphan_that_holds_standard_streams(self):
        started = time.monotonic()
        pid = make_blocking(
            spawn_grandchild_holding_standard_streams,
            timeout=5,
            gevent_friendly=False,
        )(10)
        elapsed = time.monotonic() - started
        try:
            self.assertLess(elapsed, 5)
        finally:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    def test_worker_reports_exit_code_and_stderr_when_it_dies_before_ack(self):
        failing_script = (
            "import sys\n"
            "sys.stderr.write('worker import failed\\n')\n"
            "sys.stderr.flush()\n"
            "raise SystemExit(23)\n"
        )
        with server_context(gevent_friendly=False) as server:
            with tempdir_context() as tempdir:
                with mock.patch("infi.blocking.worker.SCRIPT", failing_script):
                    with self.assertRaises(WorkerStartError) as raised:
                        with worker_context(
                            server,
                            tempdir,
                            timeout=5,
                            gevent_friendly=False,
                        ):
                            pass
        self.assertIn("code 23", str(raised.exception))
        self.assertIn("worker import failed", str(raised.exception))

    @unittest.skipIf(os.name == "nt", "POSIX file modes are not enforced on Windows")
    def test_worker_script_is_private_and_does_not_contain_authentication_keys(self):
        with server_context(gevent_friendly=False) as server:
            with tempdir_context() as tempdir:
                with worker_context(
                    server,
                    tempdir,
                    gevent_friendly=False,
                ) as worker:
                    script = os.path.join(tempdir, "script.py")
                    with open(script, "rb") as stream:
                        contents = stream.read()
                    for filename in ("script.py", "stdout.txt", "stderr.txt", "log.txt"):
                        path = os.path.join(tempdir, filename)
                        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
                    self.assertNotIn(server.get_authkey(), contents)
                    self.assertNotIn(worker.logging_authkey, contents)


class LoggingHandlerTestCase(unittest.TestCase):
    def test_dropped_records_are_counted_and_reported_after_recovery(self):
        class RecoveringClient(object):
            def __init__(self):
                self.calls = []
                self.fail = True

            def call(self, method, payload):
                if self.fail:
                    self.fail = False
                    raise OSError("temporarily unavailable")
                self.calls.append((method, pickle.loads(payload)))

            def close(self):
                pass

        client = RecoveringClient()
        handler = LoggingHandler(client, "worker-id")
        try:
            first = logging.LogRecord("test", logging.INFO, __file__, 1, "first", (), None)
            second = logging.LogRecord("test", logging.INFO, __file__, 1, "second", (), None)
            handler.handle(first)
            self.assertEqual(handler.get_dropped_record_count(), 1)
            handler.handle(second)
            self.assertEqual(handler.get_dropped_record_count(), 0)
            messages = [record.getMessage() for _, record in client.calls]
            self.assertIn(
                "worker worker-id dropped 1 log records while the logging channel was unavailable",
                messages,
            )
            self.assertIn("second (message from worker worker-id)", messages)
        finally:
            handler.close()

    def test_unreported_log_drops_are_persisted_for_worker_cleanup(self):
        class FailingClient(object):
            def call(self, method, payload):
                raise OSError("logging channel unavailable")

            def close(self):
                pass

        with tempdir_context() as tempdir:
            drop_report_path = os.path.join(tempdir, "dropped-logs.txt")
            handler = LoggingHandler(
                FailingClient(),
                "worker-id",
                drop_report_path=drop_report_path,
            )
            try:
                record = logging.LogRecord(
                    "test",
                    logging.INFO,
                    __file__,
                    1,
                    "record",
                    (),
                    None,
                )
                handler.handle(record)
            finally:
                handler.close()
            with open(drop_report_path, "r") as stream:
                self.assertEqual(stream.read(), "1")

    def test_worker_logging_uses_a_persistent_channel_for_a_burst(self):
        for gevent_friendly in (False, True):
            with self.subTest(gevent_friendly=gevent_friendly):
                with self.assertLogs(__name__, level="WARNING") as captured:
                    self.assertEqual(
                        make_blocking(
                            log_many_records,
                            gevent_friendly=gevent_friendly,
                        )(50),
                        50,
                    )
                burst_records = [
                    message for message in captured.output if "burst record" in message
                ]
                self.assertEqual(len(burst_records), 50)


class OptionalDependencyTestCase(unittest.TestCase):
    def test_gevent_detection_does_not_import_the_transport_module(self):
        with mock.patch("importlib.util.find_spec", return_value=None) as find_spec:
            self.assertFalse(can_use_gevent_rpc())
        find_spec.assert_called_once_with("gevent")

        with mock.patch("importlib.util.find_spec", return_value=object()) as find_spec:
            self.assertTrue(can_use_gevent_rpc())
        find_spec.assert_called_once_with("gevent")
