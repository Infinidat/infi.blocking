import contextlib
import hashlib
import hmac
import io
import logging
import math
import os
import select
import socket
import time
import traceback
import uuid
from multiprocessing.connection import Connection

from .background import make_thread_runner


logger = logging.getLogger(__name__)

_HOST = "127.0.0.1"
_STOP_METHOD = "__infi_blocking_stop__"
_STATUS_OK = "ok"
_STATUS_ERROR = "error"
_AUTH_PREFIX = b"INFI_BLOCKING_AUTH_V1\0"
_AUTH_CLIENT_CONTEXT = b"infi.blocking client\0"
_AUTH_SERVER_CONTEXT = b"infi.blocking server\0"
_AUTH_CHALLENGE_SIZE = 32
_AUTH_DIGEST_SIZE = hashlib.sha256().digest_size
_AUTH_TIMEOUT = 5
_SHUTDOWN_TIMEOUT = 5
_STOP_POLL_INTERVAL = 0.05


try:
    from gevent.monkey import get_original
except ImportError:  # pragma: no cover - gevent is an optional transport extra
    _ORIGINAL_SOCKET = socket.socket
    _ORIGINAL_SELECT = select.select
    _ORIGINAL_POLL = getattr(select, "poll", None)
else:
    _ORIGINAL_SOCKET = get_original("socket", "socket")
    _ORIGINAL_SELECT = get_original("select", "select")
    try:
        _ORIGINAL_POLL = get_original("select", "poll")
    except AttributeError:  # Windows has select(), but no poll().
        _ORIGINAL_POLL = None


class TransportError(Exception):
    pass


class TransportTimeout(TransportError):
    pass


class TransportAuthenticationError(TransportError):
    pass


class TransportAuthenticationTimeout(TransportAuthenticationError, TransportTimeout):
    pass


class TransportClosed(TransportError):
    pass


class RemoteCallError(TransportError):
    def __init__(self, exception_type, message, remote_traceback):
        super().__init__("{}: {}\n{}".format(exception_type, message, remote_traceback))
        self.exception_type = exception_type
        self.remote_traceback = remote_traceback


class Server:
    allowed_methods = frozenset()
    background_runner_factory = staticmethod(make_thread_runner)

    def __init__(self, authkey=None):
        self._authkey = os.urandom(32) if authkey is None else bytes(authkey)
        self._listener = _BlockingSocketListener()
        self._address = self._listener.get_address()
        self._id = str(uuid.uuid4())
        self._stopping = False
        self._cancel_io = False
        self._thread = None

    def start(self):
        if self._thread is not None:
            raise RuntimeError("server has already been started")
        try:
            self._thread = self.background_runner_factory(
                target=self.serve_forever,
                name="infi-blocking-{}".format(self._id),
            )
        except BaseException:
            # Direct Server users may patch gevent after constructing the
            # listener. A rejected runner must not leave that socket open.
            self.request_stop()
            self._listener.close()
            raise
        self._thread.start()
        self._log(logging.DEBUG, "%s %s started", self.__class__.__name__, self._id)

    def _log(self, level, message, *args, **kwargs):
        logger.log(level, message, *args, **kwargs)

    def serve_forever(self):
        try:
            while not self._stopping:
                try:
                    connection = self._listener.accept(stopped=lambda: self._stopping)
                except (EOFError, OSError, TransportClosed):
                    if self._stopping:
                        break
                    raise
                connection.stopped = lambda: self._cancel_io
                try:
                    _authenticate_server(connection, self._authkey)
                except TransportAuthenticationError as error:
                    connection.close()
                    if self._stopping:
                        break
                    self._log(
                        logging.WARNING,
                        "rejected unauthenticated connection to server %s: %s",
                        self._id,
                        error,
                    )
                    continue
                self._handle_connection(connection)
        finally:
            self._stopping = True
            self._listener.close()

    def _handle_connection(self, connection):
        with connection:
            while not self._stopping:
                method_name = None
                try:
                    try:
                        request = connection.recv()
                    except (EOFError, OSError, TransportClosed):
                        return
                    method_name, args = request
                    result = self._dispatch(method_name, args)
                    response = (_STATUS_OK, result)
                except BaseException as error:
                    self._log(
                        logging.ERROR,
                        "RPC method %r failed in server %s with %s",
                        method_name,
                        self._id,
                        "{}.{}".format(
                            error.__class__.__module__,
                            error.__class__.__name__,
                        ),
                        exc_info=False,
                    )
                    response = (
                        _STATUS_ERROR,
                        "{}.{}".format(error.__class__.__module__, error.__class__.__name__),
                        str(error),
                        _format_exception_without_locals(error),
                    )
                try:
                    connection.send(response)
                except (EOFError, OSError, TransportClosed):
                    self._log(logging.DEBUG, "RPC peer disconnected before receiving a response")
                    return
                if self._stopping:
                    return

    def _dispatch(self, method_name, args):
        if method_name == _STOP_METHOD:
            self.request_stop(graceful=True)
            return None
        if method_name not in self.allowed_methods:
            raise AttributeError("RPC method {!r} is not allowed".format(method_name))
        if not isinstance(args, tuple):
            raise TypeError("RPC arguments must be a tuple")
        return getattr(self, method_name)(*args)

    def request_stop(self, graceful=False):
        self._stopping = True
        # A shutdown RPC may send its final response. External shutdown must
        # also interrupt an idle/partial read, authentication, or blocked write.
        if not graceful:
            self._cancel_io = True

    def join(self, timeout=None):
        if self._thread is not None:
            self._thread.join(timeout)

    def ensure_stopped(self, timeout=None):
        timeout = _SHUTDOWN_TIMEOUT if timeout is None else timeout
        self.request_stop()
        if self._thread is None:
            self._listener.close()
            return
        # Only the serving thread closes its sockets. In particular, closing a
        # descriptor from another thread is not a portable way to wake recv().
        # Its I/O waits check the stop flag, so no second connection is needed.
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise TransportTimeout("server did not stop before the timeout")
        self._log(logging.DEBUG, "%s %s stopped", self.__class__.__name__, self._id)

    def get_port(self):
        return self._address[1]

    def get_authkey(self):
        return self._authkey

    def get_id(self):
        return self._id


class Client:
    def __init__(self, port, authkey, timeout=None):
        self._port = int(port)
        self._authkey = bytes(authkey)
        self._timeout = timeout
        self._connection = None

    def call(self, method_name, *args):
        try:
            return self._call_with_deadline(method_name, args, _deadline(self._timeout))
        finally:
            args = ()

    def _call_with_deadline(self, method_name, args, deadline):
        try:
            return self._call(method_name, args, deadline)
        except BaseException as error:
            self.close()
            _clear_exception_frames(error)
            raise
        finally:
            # This frame is still executing while the exception is propagated,
            # so clear_frames() cannot clear it for us.
            args = ()

    def _call(self, method_name, args, deadline):
        try:
            connection = self._get_connection(deadline)
            with connection.io_deadline(deadline):
                connection.send((method_name, args))
                response = connection.recv()
        except (EOFError, OSError) as error:
            raise TransportClosed("RPC connection was closed") from error

        if not isinstance(response, tuple) or not response:
            raise TransportError("invalid RPC response")
        if response[0] == _STATUS_OK and len(response) == 2:
            return response[1]
        if response[0] == _STATUS_ERROR and len(response) == 4:
            raise RemoteCallError(response[1], response[2], response[3])
        raise TransportError("invalid RPC response")

    def _get_connection(self, deadline=None):
        if self._connection is None:
            connection = _connect(self._port, deadline=deadline)
            try:
                _authenticate_client(
                    connection,
                    self._authkey,
                    deadline=deadline,
                )
            except BaseException:
                connection.close()
                raise
            self._connection = connection
        return self._connection

    def close(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def get_port(self):
        return self._port

    def get_authkey(self):
        return self._authkey


timeout_exceptions = (TransportTimeout, TransportClosed)


class _BlockingSocketListener:
    """A loopback listener that is unaffected by gevent monkey-patching."""

    def __init__(self):
        self._socket = _ORIGINAL_SOCKET(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._socket.setblocking(False)
            self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._socket.bind((_HOST, 0))
            self._socket.listen(64)
        except BaseException:
            self._socket.close()
            raise

    def accept(self, stopped=None):
        while True:
            _wait_socket(self._socket, readable=True, stopped=stopped)
            try:
                descriptor, address = self._socket._accept()
            except (BlockingIOError, InterruptedError):
                continue
            # socket.socket.accept() looks up socket() in its module globals,
            # which gevent may have replaced even on an original listener.
            client = _ORIGINAL_SOCKET(
                self._socket.family, self._socket.type, self._socket.proto,
                fileno=descriptor,
            )
            return _SocketConnection(client)

    def close(self):
        self._socket.close()

    def get_address(self):
        return self._socket.getsockname()


def _connect(port, deadline=None):
    client = _ORIGINAL_SOCKET(socket.AF_INET, socket.SOCK_STREAM)
    try:
        client.settimeout(_remaining(deadline))
        client.connect((_HOST, int(port)))
        return _SocketConnection(client)
    except socket.timeout as error:
        client.close()
        raise TransportTimeout("RPC connection timed out") from error
    except BaseException:
        client.close()
        raise


def _deadline(timeout):
    return None if timeout is None else time.monotonic() + max(0, timeout)


def _remaining(deadline):
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TransportTimeout("RPC I/O deadline expired")
    return remaining


def _wait_socket(sock, readable, deadline=None, stopped=None):
    while True:
        if stopped is not None and stopped():
            raise TransportClosed("server is stopping")
        timeout = _remaining(deadline)
        if stopped is not None:
            timeout = _STOP_POLL_INTERVAL if timeout is None else min(timeout, _STOP_POLL_INTERVAL)
        try:
            ready = _socket_ready(sock, readable, timeout)
        except InterruptedError:
            continue
        if ready:
            if stopped is not None and stopped():
                raise TransportClosed("server is stopping")
            _remaining(deadline)
            return


def _socket_ready(sock, readable, timeout):
    # poll() avoids select()'s descriptor-number limit on Unix hosts with many
    # open device handles. Windows select() works with socket objects instead.
    if _ORIGINAL_POLL is not None:
        poller = _ORIGINAL_POLL()
        poller.register(sock, select.POLLIN if readable else select.POLLOUT)
        return bool(poller.poll(None if timeout is None else math.ceil(timeout * 1000)))
    ready = _ORIGINAL_SELECT([sock] if readable else [], [] if readable else [sock], [], timeout)
    return bool(ready[0] or ready[1])


class _SocketConnection(Connection):
    """Keep stdlib framing/pickling, but bound every partial socket read/write.

    Connection's default _recv/_send bypass socket timeouts. These two hooks
    use original nonblocking sockets and poll/select, including on Windows, and
    keep one deadline across the header, body, and all partial transfers.
    """

    def __init__(self, sock):
        self._socket = sock
        self._socket.setblocking(False)
        self._deadline = None
        self.stopped = None
        super().__init__(sock.fileno())

    @contextlib.contextmanager
    def io_deadline(self, deadline):
        previous = self._deadline
        self._deadline = deadline if previous is None else (
            previous if deadline is None else min(previous, deadline)
        )
        try:
            yield
        finally:
            self._deadline = previous

    def _send(self, buf):
        data = memoryview(buf)
        while data:
            _wait_socket(self._socket, False, self._deadline, self.stopped)
            try:
                sent = self._socket.send(data)
            except (BlockingIOError, InterruptedError):
                continue
            if sent == 0:
                raise EOFError
            data = data[sent:]

    def _recv(self, size):
        if size < 0:
            raise OSError("invalid message length")
        result = io.BytesIO()
        remaining = size
        while remaining:
            _wait_socket(self._socket, True, self._deadline, self.stopped)
            try:
                chunk = self._socket.recv(min(remaining, 65536))
            except (BlockingIOError, InterruptedError):
                continue
            if not chunk:
                raise EOFError
            result.write(chunk)
            remaining -= len(chunk)
        return result

    def _close(self):
        self._socket.close()

    def _poll(self, timeout):
        return _socket_ready(self._socket, True, timeout)


@contextlib.contextmanager
def _authentication_io(connection, timeout=_AUTH_TIMEOUT, deadline=None):
    authentication_deadline = _deadline(timeout)
    if deadline is not None:
        authentication_deadline = min(authentication_deadline, deadline)
    try:
        with connection.io_deadline(authentication_deadline):
            yield
    except TransportTimeout as error:
        raise TransportAuthenticationTimeout("authentication timed out") from error
    except (EOFError, OSError, TransportClosed) as error:
        raise TransportAuthenticationError("authentication connection was closed") from error


def _authenticate_server(connection, authkey, timeout=_AUTH_TIMEOUT):
    with _authentication_io(connection, timeout):
        server_challenge = os.urandom(_AUTH_CHALLENGE_SIZE)
        connection.send_bytes(_AUTH_PREFIX + server_challenge)
        response = _receive_auth_message(
            connection,
            _AUTH_CHALLENGE_SIZE + _AUTH_DIGEST_SIZE,
        )
        if len(response) != _AUTH_CHALLENGE_SIZE + _AUTH_DIGEST_SIZE:
            raise TransportAuthenticationError("invalid authentication response")

        client_challenge = response[:_AUTH_CHALLENGE_SIZE]
        client_digest = response[_AUTH_CHALLENGE_SIZE:]
        expected_client_digest = _digest(authkey, _AUTH_CLIENT_CONTEXT, server_challenge)
        if not hmac.compare_digest(client_digest, expected_client_digest):
            raise TransportAuthenticationError("client authentication failed")

        connection.send_bytes(_digest(authkey, _AUTH_SERVER_CONTEXT, client_challenge))


def _authenticate_client(connection, authkey, timeout=_AUTH_TIMEOUT, deadline=None):
    with _authentication_io(connection, timeout, deadline):
        message = _receive_auth_message(
            connection,
            len(_AUTH_PREFIX) + _AUTH_CHALLENGE_SIZE,
            timeout=timeout,
        )
        if not message.startswith(_AUTH_PREFIX):
            raise TransportAuthenticationError("invalid authentication challenge")

        server_challenge = message[len(_AUTH_PREFIX):]
        if len(server_challenge) != _AUTH_CHALLENGE_SIZE:
            raise TransportAuthenticationError("invalid authentication challenge")

        client_challenge = os.urandom(_AUTH_CHALLENGE_SIZE)
        client_digest = _digest(authkey, _AUTH_CLIENT_CONTEXT, server_challenge)
        connection.send_bytes(client_challenge + client_digest)

        server_digest = _receive_auth_message(
            connection,
            _AUTH_DIGEST_SIZE,
            timeout=timeout,
        )
        expected_server_digest = _digest(authkey, _AUTH_SERVER_CONTEXT, client_challenge)
        if not hmac.compare_digest(server_digest, expected_server_digest):
            raise TransportAuthenticationError("server authentication failed")


def _receive_auth_message(connection, maximum_size, timeout=_AUTH_TIMEOUT):
    with _authentication_io(connection, timeout):
        return connection.recv_bytes(maximum_size)


def _digest(authkey, context, challenge):
    return hmac.new(authkey, context + challenge, hashlib.sha256).digest()


def _format_exception_without_locals(error):
    return "".join(
        traceback.TracebackException.from_exception(
            error,
            capture_locals=False,
        ).format()
    )


def _clear_exception_frames(error):
    """Drop unwound payload frames, including suppressed exception contexts.

    Keep exception types, attributes, messages and traceback locations intact.
    Active boundary frames must clear their own arguments in finally blocks.
    This cannot redact secrets an application puts in exception messages.
    """
    pending = [error]
    seen = set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        traceback.clear_frames(current.__traceback__)
        pending.extend(
            linked for linked in (current.__cause__, current.__context__)
            if linked is not None
        )
