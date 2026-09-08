import contextlib
import logging
import os
import pickle
import subprocess
import types

import tblib

logger = logging.getLogger(__name__)

SCRIPT = """# -*- coding: utf-8 -*-
import sys
import logging
import os
import contextlib

sys.path = {path!r}
server_port = {server_port!r}
server_authkey = {server_authkey!r}
logging_port = {logging_port!r}
logging_authkey = {logging_authkey!r}
gevent_friendly = {gevent_friendly!r}
tempdir = {tempdir!r}
worker_id = {worker_id!r}
patch_gevent = {patch_gevent!r}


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


class Worker(object):
    def __init__(self, server, tempdir, gevent_friendly, patch_gevent=None):
        from .worker_process import get_rpc
        self.server = server
        self.tempdir = tempdir
        self.gevent_friendly = gevent_friendly
        self.patch_gevent = patch_gevent
        self._process = None
        self._stdout_chunks = []
        self._stderr_chunks = []
        self._reader_threads = []
        self._id = os.path.basename(tempdir)
        self.logging_port = self.server.get_port()
        self.logging_authkey = self.server.get_authkey()

        for handler in logging.root.handlers:
            if isinstance(handler, LoggingHandler):
                logging_client = handler.get_client()
                self.logging_port = logging_client.get_port()
                self.logging_authkey = logging_client.get_authkey()

        rpc = get_rpc(gevent_friendly)
        self.client_class, self.timeout_exceptions = rpc.Client, rpc.timeout_exceptions
        self._background_runner_factory = rpc.make_background_runner

    @contextlib.contextmanager
    def client_context(self, timeout):
        server_port = self.server.get_child_port()
        logger.debug("worker {} attempting to connect to child over port {} with timeout {}".format(self._id, server_port, timeout))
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
        with self.client_context(timeout) as child:
            try:
                logger.debug('worker {} client connected to server'.format(self._id))
                response = child.call(call_method, *call_args)
                result = pickle.loads(response)
            except self.timeout_exceptions as error:
                raise Timeout() from error
            except Exception:
                logger.exception("caught unhandled rpc exception")
                raise
            logger.debug("worker %s received child RPC result", self._id)
            if result['code'] == 'error':
                _type, value, tb = result['result']
                raise value.with_traceback(tb.as_traceback())
            return result['result']

    def run(self, target, args=None, kwargs=None, timeout=None):
        target_name = getattr(target, "__qualname__", target.__class__.__name__)
        logger.debug(
            "worker {} running {} with timeout {!r}".format(
                self._id,
                target_name,
                timeout,
            )
        )
        call_method, call_args = self.prepare(target, args, kwargs)
        return self.call(call_method, call_args, timeout=timeout)

    def prepare(self, target, args=None, kwargs=None):
        args = tuple() if args is None else args
        kwargs = dict() if kwargs is None else kwargs
        assert callable(target)

        if isinstance(target, types.MethodType):
            call_args = (pickle.dumps(target.__self__), pickle.dumps(target.__func__.__name__),
                         pickle.dumps(args), pickle.dumps(kwargs))
            call_method = 'run_method'
        else:
            call_args = pickle.dumps(target), pickle.dumps(args), pickle.dumps(kwargs)
            call_method = 'run_func'
        return call_method, call_args

    def start(self):
        from os import path
        from sys import executable, path as sys_path

        script = path.join(self.tempdir, 'script.py')
        with open(script, 'w') as fd:
            kwargs = dict(path=sys_path,
                          server_port=self.server.get_port(),
                          server_authkey=self.server.get_authkey(),
                          gevent_friendly=self.gevent_friendly,
                          worker_id=self._id,
                          tempdir=self.tempdir,
                          logging_port=self.logging_port,
                          logging_authkey=self.logging_authkey,
                          patch_gevent=self.patch_gevent)
            fd.write(SCRIPT.format(**kwargs))
        logger.debug("starting worker {}: {} {}".format(self._id, executable, script))
        self._process = subprocess.Popen(
            [executable, script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=False,
        )
        self._reader_threads = [
            self._start_reader(self._process.stdout, self._stdout_chunks, "stdout"),
            self._start_reader(self._process.stderr, self._stderr_chunks, "stderr"),
        ]

    def _start_reader(self, stream, chunks, stream_name):
        thread = self._background_runner_factory(
            target=self._read_stream,
            args=(stream, chunks),
            name="infi-blocking-{}-{}".format(self._id, stream_name),
        )
        thread.start()
        return thread

    @staticmethod
    def _read_stream(stream, chunks):
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            stream.close()

    def _join_readers(self):
        for thread in self._reader_threads:
            thread.join()

    def is_running(self):
        return self._process is not None and self._process.poll() is None

    def wait(self, timeout=None):
        if self._process is not None:
            try:
                self._process.wait(timeout=timeout)
            except subprocess.TimeoutExpired as error:
                raise Timeout() from error
            self._join_readers()

    def shutdown(self, timeout=None):
        if not self.server.get_child_port():
            return
        with self.client_context(timeout) as child:
            try:
                child.call('shutdown')
            except self.timeout_exceptions:
                pass
        self.wait(timeout)

    def get_exitcode(self):
        if self._process is not None:
            return self._process.poll()

    def ensure_stopped(self):
        if self._process is None:
            return
        if self._process.poll() is None:
            try:
                self._process.terminate()
                self._process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._process.kill()
                self._process.wait()
            except Exception:
                logger.exception("could not stop {}".format(self._process))
        self._join_readers()
        stdout = b''.join(self._stdout_chunks)
        stderr = b''.join(self._stderr_chunks)
        if stdout:
            logger.debug(stdout.decode(errors='replace'))
        if stderr:
            logger.debug(stderr.decode(errors='replace'))
        logger.debug("worker {} stopped with exit code {}".format(self._id, self.get_exitcode()))

    def get_id(self):
        return self._id


class LoggingHandler(logging.Handler):
    def __init__(self, client, worker_id, *args, **kwargs):
        self._client = client
        self._worker_id = worker_id
        super(LoggingHandler, self).__init__(*args, **kwargs)

    def get_client(self):
        return self._client

    def handle(self, record):
        record.msg += ' (message from worker {})'.format(self._worker_id)
        if record.exc_info:
            record.exc_info = (record.exc_info[0], record.exc_info[1], tblib.Traceback(record.exc_info[2]))
        try:
            self._client.call('log', pickle.dumps(record))
        except Exception:
            pass
