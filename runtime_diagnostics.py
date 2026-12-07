"""Safe server diagnostics for HTTP, sockets and background execution."""

import json
import logging
import os
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from uuid import uuid4

from flask import Flask, g, has_request_context, request


diagnostics = logging.getLogger('TelegramAutomation.diagnostics')
SLOW_REQUEST_MS = 750


def record_event(event, level=logging.INFO, **fields):
    if has_request_context():
        fields.setdefault('trace_id', getattr(g, 'diagnostic_id', None))
        if request.url_rule is not None:
            fields.setdefault('route', request.url_rule.rule)
    diagnostics.log(level, json.dumps({'event': event, **fields}, ensure_ascii=False))


def report_exception(event, error, **fields):
    """Record types and stack locations without exception text or local values."""
    chain = []
    seen = set()
    while error is not None and id(error) not in seen and len(chain) < 4:
        seen.add(id(error))
        frames = traceback.extract_tb(error.__traceback__)[-12:]
        item = {
            'type': type(error).__name__,
            'stack': [f'{os.path.basename(frame.filename)}:{frame.lineno}:{frame.name}' for frame in frames],
        }
        if getattr(error, 'sqlite_errorname', None):
            item['sqlite_code'] = error.sqlite_errorname
        if isinstance(error, OSError) and error.errno is not None:
            item['errno'] = error.errno
        chain.append(item)
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    record_event(event, logging.ERROR, exceptions=chain, **fields)


@contextmanager
def observe_phase(phase):
    start = time.perf_counter()
    try:
        yield
    finally:
        elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
        if elapsed_ms >= SLOW_REQUEST_MS:
            record_event('phase.slow', logging.WARNING, phase=phase, duration_ms=elapsed_ms)


class DiagnosticFlask(Flask):
    def log_exception(self, exc_info):
        report_exception('http.exception', exc_info[1], method=request.method)


def install_http_diagnostics(app):
    @app.before_request
    def start_diagnostics():
        g.diagnostic_id = uuid4().hex
        g.diagnostic_started_at = time.perf_counter()

    @app.after_request
    def finish_diagnostics(response):
        elapsed_ms = round((time.perf_counter() - g.diagnostic_started_at) * 1000, 1)
        response.headers['X-Request-ID'] = g.diagnostic_id
        if not request.path.startswith('/api/'):
            if response.status_code >= 400:
                record_event('http.failed', logging.WARNING, method=request.method, status=response.status_code,
                             duration_ms=elapsed_ms)
            return response

        response.headers.add('Server-Timing', f'app;dur={elapsed_ms}')
        reported_failure = False
        if (response.status_code < 400 and response.is_json and not response.is_streamed
                and 0 < (response.content_length or 0) <= 4096):
            body = response.get_json(silent=True)
            reported_failure = isinstance(body, dict) and body.get('success') is False
        if response.status_code >= 400 or reported_failure or elapsed_ms >= SLOW_REQUEST_MS:
            level = logging.ERROR if response.status_code >= 500 else logging.WARNING
            event = 'http.failed' if response.status_code >= 400 or reported_failure else 'http.slow'
            record_event(event, level, method=request.method, status=response.status_code,
                         duration_ms=elapsed_ms, reported_failure=reported_failure)
        return response


def observe_asyncio_error(loop, context):
    error = context.get('exception')
    if error is not None:
        report_exception('asyncio.unhandled', error)
    else:
        record_event('asyncio.unhandled', logging.ERROR, error_type='LoopError')


def install_process_diagnostics():
    def thread_error(args):
        if args.exc_type is not SystemExit:
            report_exception('thread.unhandled', args.exc_value)

    def process_error(error_type, error, tb):
        if error_type is not KeyboardInterrupt:
            report_exception('process.unhandled', error)

    threading.excepthook = thread_error
    sys.excepthook = process_error
