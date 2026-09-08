import hashlib
import hmac
import logging
import os
import socket
import traceback
import uuid
from multiprocessing import AuthenticationError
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


try:
    from gevent.monkey import get_original
except ImportError:  # pragma: no cover - gevent is an optional transport extra
    _ORIGINAL_SOCKET = socket.socket
else:
    _ORIGINAL_SOCKET = get_original("socket", "socket")


class TransportError(Exception):
    pass


class TransportTimeout(TransportError):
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
        self._thread = None

    def start(self):
        if self._thread is not None:
            raise RuntimeError("server has already been started")
        self._thread = self.background_runner_factory(
            target=self.serve_forever,
            name="infi-blocking-{}".format(self._id),
        )
        self._thread.start()
        logger.debug("%s %s started", self.__class__.__name__, self._id)

    def serve_forever(self):
        try:
            while not self._stopping:
                try:
                    connection = self._listener.accept()
                except (EOFError, OSError):
                    if self._stopping:
                        break
                    raise
                _make_connection_blocking(connection)
                try:
                    _authenticate_server(connection, self._authkey)
                except AuthenticationError as error:
                    connection.close()
                    logger.warning(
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
            try:
                method_name, args = connection.recv()
                result = self._dispatch(method_name, args)
                response = (_STATUS_OK, result)
            except EOFError:
                return
            except BaseException as error:
                logger.exception("unhandled RPC exception in server %s", self._id)
                response = (
                    _STATUS_ERROR,
                    "{}.{}".format(error.__class__.__module__, error.__class__.__name__),
                    str(error),
                    traceback.format_exc(),
                )
            try:
                connection.send(response)
            except (EOFError, OSError):
                logger.debug("RPC peer disconnected before receiving a response")

    def _dispatch(self, method_name, args):
        if method_name == _STOP_METHOD:
            self.request_stop()
            return None
        if method_name not in self.allowed_methods:
            raise AttributeError("RPC method {!r} is not allowed".format(method_name))
        if not isinstance(args, tuple):
            raise TypeError("RPC arguments must be a tuple")
        return getattr(self, method_name)(*args)

    def request_stop(self):
        self._stopping = True

    def join(self, timeout=None):
        if self._thread is not None:
            self._thread.join(timeout)

    def ensure_stopped(self, timeout=None):
        if self._thread is None:
            self.request_stop()
            self._listener.close()
            return
        if self._thread.is_alive() and not self._stopping:
            try:
                Client(self.get_port(), self.get_authkey(), timeout=timeout).call(_STOP_METHOD)
            except TransportError:
                self.request_stop()
                self._listener.close()
        self._thread.join(timeout)
        if self._thread.is_alive():
            raise TransportTimeout("server did not stop before the timeout")
        logger.debug("%s %s stopped", self.__class__.__name__, self._id)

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

    def call(self, method_name, *args):
        try:
            connection = _connect(self._port)
            _make_connection_blocking(connection)
            with connection:
                _authenticate_client(connection, self._authkey)
                connection.send((method_name, args))
                if not connection.poll(self._timeout):
                    raise TransportTimeout(
                        "RPC call {!r} timed out after {} seconds".format(method_name, self._timeout)
                    )
                response = connection.recv()
        except TransportTimeout:
            raise
        except AuthenticationError:
            raise
        except (EOFError, OSError) as error:
            raise TransportClosed("RPC connection was closed") from error

        if not isinstance(response, tuple) or not response:
            raise TransportError("invalid RPC response")
        if response[0] == _STATUS_OK and len(response) == 2:
            return response[1]
        if response[0] == _STATUS_ERROR and len(response) == 4:
            raise RemoteCallError(response[1], response[2], response[3])
        raise TransportError("invalid RPC response")

    def close(self):
        # Connections are deliberately scoped to individual calls. This keeps
        # timeout and process-failure cleanup deterministic.
        pass

    def get_port(self):
        return self._port

    def get_authkey(self):
        return self._authkey


timeout_exceptions = (TransportTimeout, TransportClosed)


class _BlockingSocketListener:
    """A loopback listener that is unaffected by gevent monkey-patching."""

    def __init__(self):
        self._socket = _ORIGINAL_SOCKET(socket.AF_INET, socket.SOCK_STREAM)
        self._socket.setblocking(True)
        self._socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._socket.bind((_HOST, 0))
        self._socket.listen(16)

    def accept(self):
        client, address = self._socket.accept()
        client.setblocking(True)
        try:
            return Connection(client.detach())
        finally:
            client.close()

    def close(self):
        self._socket.close()

    def get_address(self):
        return self._socket.getsockname()


def _connect(port):
    client = _ORIGINAL_SOCKET(socket.AF_INET, socket.SOCK_STREAM)
    client.setblocking(True)
    try:
        client.connect((_HOST, int(port)))
        return Connection(client.detach())
    finally:
        client.close()


def _make_connection_blocking(connection):
    """Keep multiprocessing.Connection compatible with gevent-patched sockets.

    multiprocessing.connection reads and writes detached socket descriptors
    directly.  When gevent created the socket, that descriptor remains in
    non-blocking mode and a normal ``recv()`` can fail with EAGAIN.  RPC calls
    already run in a thread pool in gevent-friendly mode, so these private
    transport sockets must use their normal blocking semantics.
    """
    descriptor = connection.fileno()
    try:
        os.set_blocking(descriptor, True)
        return
    except (AttributeError, OSError):
        # os.set_blocking() is not available for every kind of descriptor on
        # every supported Python/Windows combination.
        raw_socket = _ORIGINAL_SOCKET(fileno=descriptor)
        try:
            raw_socket.setblocking(True)
        finally:
            raw_socket.detach()


def _authenticate_server(connection, authkey):
    server_challenge = os.urandom(_AUTH_CHALLENGE_SIZE)
    connection.send_bytes(_AUTH_PREFIX + server_challenge)

    response = _receive_auth_message(
        connection,
        _AUTH_CHALLENGE_SIZE + _AUTH_DIGEST_SIZE,
    )
    if len(response) != _AUTH_CHALLENGE_SIZE + _AUTH_DIGEST_SIZE:
        raise AuthenticationError("invalid authentication response")

    client_challenge = response[:_AUTH_CHALLENGE_SIZE]
    client_digest = response[_AUTH_CHALLENGE_SIZE:]
    expected_client_digest = _digest(authkey, _AUTH_CLIENT_CONTEXT, server_challenge)
    if not hmac.compare_digest(client_digest, expected_client_digest):
        raise AuthenticationError("client authentication failed")

    connection.send_bytes(_digest(authkey, _AUTH_SERVER_CONTEXT, client_challenge))


def _authenticate_client(connection, authkey):
    message = _receive_auth_message(
        connection,
        len(_AUTH_PREFIX) + _AUTH_CHALLENGE_SIZE,
    )
    if not message.startswith(_AUTH_PREFIX):
        raise AuthenticationError("invalid authentication challenge")

    server_challenge = message[len(_AUTH_PREFIX):]
    if len(server_challenge) != _AUTH_CHALLENGE_SIZE:
        raise AuthenticationError("invalid authentication challenge")

    client_challenge = os.urandom(_AUTH_CHALLENGE_SIZE)
    client_digest = _digest(authkey, _AUTH_CLIENT_CONTEXT, server_challenge)
    connection.send_bytes(client_challenge + client_digest)

    server_digest = _receive_auth_message(connection, _AUTH_DIGEST_SIZE)
    expected_server_digest = _digest(authkey, _AUTH_SERVER_CONTEXT, client_challenge)
    if not hmac.compare_digest(server_digest, expected_server_digest):
        raise AuthenticationError("server authentication failed")


def _receive_auth_message(connection, maximum_size):
    if not connection.poll(_AUTH_TIMEOUT):
        raise AuthenticationError("authentication timed out")
    try:
        return connection.recv_bytes(maximum_size)
    except (EOFError, OSError) as error:
        raise AuthenticationError("authentication connection was closed") from error


def _digest(authkey, context, challenge):
    return hmac.new(authkey, context + challenge, hashlib.sha256).digest()
