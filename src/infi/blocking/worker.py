import contextlib
import copy
import logging
import os
import pickle
import subprocess
import time
import types

import tblib

from .background import validate_thread_transport
from .transport import _clear_exception_frames

logger = logging.getLogger(__name__)

SCRIPT = """# -*- coding: utf-8 -*-
import sys
import logging
import os
import contextlib
import pickle

sys.path = {path!r}
server_port = {server_port!r}
logging_port = {logging_port!r}
gevent_friendly = {gevent_friendly!r}
tempdir = {tempdir!r}
worker_id = {worker_id!r}
patch_gevent = {patch_gevent!r}

bootstrap = pickle.load(sys.stdin.buffer)
server_authkey = bootstrap['server_authkey']
logging_authkey = bootstrap['logging_authkey']
del bootstrap
# Keep sys.stdin and sys.__stdin__ usable for imports that inspect standard
# streams (for example IPython). Replace the bootstrap pipe at the descriptor
# level so reads return EOF without closing the Python stream objects.
with open(os.devnull, 'rb') as null_stdin:
    os.dup2(null_stdin.fileno(), sys.stdin.fileno())

from infi.blocking.worker_process import main

main(
    server_port,
    server_authkey,
    logging_port,
    logging_authkey,
    gevent_friendly,
    tempdir,
    worker_id,
    patch_gevent,
)
"""


class Timeout(Exception):
    pass


class WorkerStartError(Timeout):
    pass


class Worker(object):
    def __init__(self, server, tempdir, gevent_friendly, patch_gevent=None):
        if not gevent_friendly:
            validate_thread_transport()
        from .worker_process import get_rpc

        self.server = server
        self.tempdir = tempdir
        self.gevent_friendly = gevent_friendly
        self.patch_gevent = patch_gevent
        self._process = None
        self._bootstrap_error = None
        self._id = os.path.basename(tempdir)
        self._stdout_path = os.path.join(tempdir, "stdout.txt")
        self._stderr_path = os.path.join(tempdir, "stderr.txt")
        self._dropped_logs_path = os.path.join(tempdir, "dropped-logs.txt")

        rpc = get_rpc(gevent_friendly)
        self.client_class = rpc.Client
        self.timeout_exceptions = rpc.timeout_exceptions
        # Logging has a dedicated server because its persistent connection
        # must never prevent the control server from accepting ACK or shutdown.
        self._logging_server = rpc.LoggingServer()
        self.logging_port = self._logging_server.get_port()
        self.logging_authkey = self._logging_server.get_authkey()

    @contextlib.contextmanager
    def client_context(self, timeout):
        server_port = self.server.get_child_port()
        logger.debug(
            "worker {} attempting to connect to child over port {} with timeout {}".format(
                self._id,
                server_port,
                timeout,
            )
        )
        child = self.client_class(
            server_port,
            self.server.get_child_authkey(),
            timeout=timeout,
        )
        with contextlib.closing(child):
            yield child

    def call(self, call_method, call_args, timeout=None):
        logger.debug(
            "worker {} calling {!r} with timeout {}".format(
                self._id,
                call_method,
                timeout,
            )
        )
        try:
            with self.client_context(timeout) as child:
                logger.debug("worker {} client connected to server".format(self._id))
                response = child.call(call_method, *call_args)
                result = pickle.loads(response)
        except self.timeout_exceptions as error:
            call_args = ()
            raise Timeout() from error
        except Exception as error:
            logger.error(
                "worker %s RPC call failed with %s",
                self._id,
                "{}.{}".format(error.__class__.__module__, error.__class__.__name__),
                exc_info=False,
            )
            call_args = ()
            raise

        logger.debug("worker %s received child RPC result", self._id)
        if result["code"] == "error":
            _type, value, tb = result["result"]
            remote_traceback = tb.as_traceback()
            call_args = ()
            response = None
            result = None
            raise value.with_traceback(remote_traceback)
        return result["result"]

    def run(self, target, args=None, kwargs=None, timeout=None):
        target_name = getattr(target, "__qualname__", target.__class__.__name__)
        logger.debug(
            "worker {} running {} with timeout {!r}".format(
                self._id,
                target_name,
                timeout,
            )
        )
        try:
            call_method, call_args = self.prepare(target, args, kwargs)
            return self.call(call_method, call_args, timeout=timeout)
        except BaseException as error:
            _clear_exception_frames(error)
            target = None
            args = None
            kwargs = None
            call_args = None
            raise

    def prepare(self, target, args=None, kwargs=None):
        args = tuple() if args is None else args
        kwargs = dict() if kwargs is None else kwargs
        assert callable(target)

        if isinstance(target, types.MethodType):
            call_args = (
                pickle.dumps(target.__self__),
                pickle.dumps(target.__func__.__name__),
                pickle.dumps(args),
                pickle.dumps(kwargs),
            )
            call_method = "run_method"
        else:
            call_args = (
                pickle.dumps(target),
                pickle.dumps(args),
                pickle.dumps(kwargs),
            )
            call_method = "run_func"
        return call_method, call_args

    def start(self):
        from os import path
        from sys import executable, path as sys_path

        script = path.join(self.tempdir, "script.py")
        with self._open_private_file(script, "w") as stream:
            stream.write(
                SCRIPT.format(
                    path=sys_path,
                    server_port=self.server.get_port(),
                    gevent_friendly=self.gevent_friendly,
                    worker_id=self._id,
                    tempdir=self.tempdir,
                    logging_port=self.logging_port,
                    patch_gevent=self.patch_gevent,
                )
            )
        os.chmod(script, 0o600)

        logger.debug("starting worker {}: {} {}".format(self._id, executable, script))
        self._logging_server.start()

        bootstrap = None
        stdout_stream = None
        stderr_stream = None
        try:
            bootstrap = pickle.dumps(
                {
                    "server_authkey": self.server.get_authkey(),
                    "logging_authkey": self.logging_authkey,
                },
                protocol=pickle.HIGHEST_PROTOCOL,
            )
            stdout_stream = self._open_private_file(self._stdout_path, "wb")
            stderr_stream = self._open_private_file(self._stderr_path, "wb")
            self._process = subprocess.Popen(
                [executable, script],
                stdin=subprocess.PIPE,
                stdout=stdout_stream,
                stderr=stderr_stream,
                close_fds=True,
            )
        finally:
            if stdout_stream is not None:
                stdout_stream.close()
            if stderr_stream is not None:
                stderr_stream.close()

        try:
            try:
                self._process.stdin.write(bootstrap)
                self._process.stdin.flush()
            except (BrokenPipeError, OSError) as error:
                self._bootstrap_error = error
        finally:
            bootstrap = None
            self._process.stdin.close()

    @staticmethod
    def _open_private_file(path, mode):
        open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if "b" in mode and hasattr(os, "O_BINARY"):
            open_flags |= os.O_BINARY
        descriptor = os.open(path, open_flags, 0o600)
        return os.fdopen(descriptor, mode)

    def is_running(self):
        return self._process is not None and self._process.poll() is None

    def wait(self, timeout=None):
        if self._process is not None:
            try:
                self._wait_for_process(timeout)
            except subprocess.TimeoutExpired as error:
                raise Timeout() from error

    def _wait_for_process(self, timeout=None):
        if not self.gevent_friendly:
            return self._process.wait(timeout=timeout)

        from gevent import sleep

        # Final worker logs are dispatched on this hub. Blocking in Popen.wait
        # here would prevent delivery and keep the worker from exiting.
        deadline = None if timeout is None else time.monotonic() + timeout
        while self._process.poll() is None:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise subprocess.TimeoutExpired(self._process.args, timeout)
            sleep(0.01 if remaining is None else min(0.01, remaining))
        return self._process.returncode

    def shutdown(self, timeout=None):
        if not self.server.get_child_port():
            return
        with self.client_context(timeout) as child:
            try:
                child.call("shutdown")
            except self.timeout_exceptions:
                pass
        self.wait(timeout)

    def get_exitcode(self):
        if self._process is not None:
            return self._process.poll()

    def get_startup_error(self):
        exitcode = self.get_exitcode()
        message = "worker exited with code {} before the readiness acknowledgement".format(
            exitcode
        )
        stderr = self._read_output(self._stderr_path, maximum_size=4096)
        if stderr:
            message += "\nworker stderr:\n{}".format(stderr.decode(errors="replace"))
        elif self._bootstrap_error is not None:
            message += "\nbootstrap channel closed before the worker accepted its configuration"
        return WorkerStartError(message)

    @staticmethod
    def _read_output(path, maximum_size=None):
        try:
            with open(path, "rb") as stream:
                if maximum_size is None:
                    return stream.read()
                return stream.read(maximum_size)
        except OSError:
            return b""

    @staticmethod
    def _output_size(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0

    def ensure_stopped(self):
        try:
            if self._process is not None and self._process.poll() is None:
                try:
                    self._process.terminate()
                    self._wait_for_process(timeout=5)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._wait_for_process(timeout=5)
                except Exception as error:
                    logger.error(
                        "could not stop worker %s: %s",
                        self._id,
                        "{}.{}".format(
                            error.__class__.__module__,
                            error.__class__.__name__,
                        ),
                        exc_info=False,
                    )

            stdout_size = self._output_size(self._stdout_path)
            stderr_size = self._output_size(self._stderr_path)
            if stdout_size or stderr_size:
                logger.debug(
                    "worker %s captured %s stdout bytes and %s stderr bytes",
                    self._id,
                    stdout_size,
                    stderr_size,
                )
            dropped_logs = self._read_dropped_log_count()
            if dropped_logs:
                logger.warning(
                    "worker %s dropped %s log records while the logging channel was unavailable",
                    self._id,
                    dropped_logs,
                )
            logger.debug(
                "worker {} stopped with exit code {}".format(
                    self._id,
                    self.get_exitcode(),
                )
            )
        finally:
            try:
                self._logging_server.ensure_stopped(timeout=5)
            except Exception as error:
                logger.error(
                    "could not stop logging server for worker %s: %s",
                    self._id,
                    "{}.{}".format(error.__class__.__module__, error.__class__.__name__),
                    exc_info=False,
                )

    def _read_dropped_log_count(self):
        contents = self._read_output(self._dropped_logs_path, maximum_size=64)
        try:
            return int(contents or b"0")
        except ValueError:
            return 0

    def get_id(self):
        return self._id


class LoggingHandler(logging.Handler):
    def __init__(self, client, worker_id, drop_report_path=None, *args, **kwargs):
        self._client = client
        self._worker_id = worker_id
        self._drop_report_path = drop_report_path
        self._dropped_records = 0
        super(LoggingHandler, self).__init__(*args, **kwargs)

    def get_client(self):
        return self._client

    def emit(self, record):
        record = copy.copy(record)
        record.msg = "{} (message from worker {})".format(
            record.getMessage(),
            self._worker_id,
        )
        record.args = ()
        if record.exc_info:
            record.exc_info = (
                record.exc_info[0],
                record.exc_info[1],
                tblib.Traceback(record.exc_info[2]),
            )
            record.exc_text = None
        try:
            self._report_dropped_records()
            self._client.call("log", pickle.dumps(record))
        except Exception:
            self._dropped_records += 1
            self._persist_dropped_record_count()

    def _report_dropped_records(self):
        if not self._dropped_records:
            return
        dropped_records = self._dropped_records
        report = logging.LogRecord(
            name=__name__,
            level=logging.WARNING,
            pathname=__file__,
            lineno=0,
            msg="worker %s dropped %s log records while the logging channel was unavailable",
            args=(self._worker_id, dropped_records),
            exc_info=None,
        )
        self._client.call("log", pickle.dumps(report))
        self._dropped_records = 0
        self._persist_dropped_record_count()

    def _persist_dropped_record_count(self):
        if self._drop_report_path is None:
            return
        try:
            if not self._dropped_records:
                try:
                    os.unlink(self._drop_report_path)
                except FileNotFoundError:
                    pass
                return
            descriptor = os.open(
                self._drop_report_path,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                0o600,
            )
            with os.fdopen(descriptor, "w") as stream:
                stream.write(str(self._dropped_records))
            os.chmod(self._drop_report_path, 0o600)
        except OSError:
            pass

    def flush(self):
        try:
            self._report_dropped_records()
        except Exception:
            pass

    def close(self):
        try:
            self.flush()
            self._client.close()
        finally:
            super(LoggingHandler, self).close()

    def get_dropped_record_count(self):
        return self._dropped_records
