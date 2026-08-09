import threading
import time
import traceback
from dataclasses import dataclass
from sqlite3 import InterfaceError
from typing import Callable, Union, Dict, Tuple
from django.conf import settings
from django.db import connections
import queue
import asyncio


@dataclass
class LongRunningTask:
    handler: Callable
    args: Tuple
    kwargs: Dict
    run: Callable[[], None]
    on_result: Union[Callable[[Union[None, 'proto_socket_django.FPSReceiverError']], None], None] = None
    is_coroutine: bool = False
    ack: bool = False


def _deliver(on_result, value):
    """Deliver a result/error to the requester, best-effort.

    The reply path crosses the channel layer (e.g. Redis) towards a client that
    may already be gone; both can raise. A failed delivery is that one request's
    problem — logged and dropped — never grounds to kill the worker thread that
    serves every other request in the process. This exact failure (Redis
    ConnectionError raised while replying, then raised again in the except
    branch) is what silently drained worker pools in production.
    """
    try:
        on_result(value)
    except Exception:
        traceback.print_exc()


class SyncWorker:
    task_queue: queue.Queue = queue.Queue()

    def __init__(self):
        self.thread = threading.Thread(target=self.runner)
        self.thread.daemon = True
        self.thread.start()
        self.last_db_check = time.time()

    def check_db(self):
        try:
            if time.time() - self.last_db_check > 10:
                self.last_db_check = time.time()
                for conn in connections.all():
                    conn.close_if_unusable_or_obsolete()
        except:
            traceback.print_exc()

    def runner(self):
        forward_exceptions = getattr(settings, 'PSD_FORWARD_EXCEPTIONS', False)
        format_exception = getattr(settings, 'PSD_EXCEPTION_FORMATTER', lambda e: str(e))

        while True:
            async_message = self.task_queue.get()
            self.check_db()
            try:
                try:
                    result = async_message.handler(*async_message.args, **async_message.kwargs)
                except InterfaceError:
                    traceback.print_exc()
                    print('restarting worker')
                    self.thread = threading.Thread(target=self.runner)
                    self.thread.daemon = True
                    self.thread.start()
                    return
                except Exception as e:
                    traceback.print_exc()
                    if forward_exceptions and async_message.ack and async_message.on_result:
                        from proto_socket_django import FPSReceiverError
                        _deliver(async_message.on_result, FPSReceiverError(format_exception(e)))
                    continue
                if async_message.on_result:
                    _deliver(async_message.on_result, result)
            except Exception:
                # Nothing may kill the worker loop. Before this guard, any exception
                # escaping the branches above (most commonly the error-reply itself
                # failing, see _deliver) ended the thread silently: the pool shrank
                # by one on every such event until no consumer was left and every
                # continue_async receiver in the process queued forever.
                traceback.print_exc()


class AsyncWorker:
    task_queue: queue.Queue = None

    def __init__(self):
        if AsyncWorker.task_queue is not None:
            raise Exception('AsyncWorker already initialized')
        AsyncWorker.task_queue = queue.Queue()
        self.thread = threading.Thread(target=self.runner)
        self.thread.daemon = True
        self.thread.start()
        self.last_db_check = time.time()

    def check_db(self):
        try:
            if time.time() - self.last_db_check > 10:
                self.last_db_check = time.time()
                for conn in connections.all():
                    conn.close_if_unusable_or_obsolete()
        except:
            traceback.print_exc()

    def runner(self):
        forward_exceptions = getattr(settings, 'PSD_FORWARD_EXCEPTIONS', False)
        format_exception = getattr(settings, 'PSD_EXCEPTION_FORMATTER', lambda e: str(e))
        while True:
            async_task = AsyncWorker.task_queue.get()
            self.check_db()
            try:
                try:
                    # fixme - figure out how to use django channels if we want to use async in a proper way
                    result = asyncio.run(async_task.handler(*async_task.args, **async_task.kwargs))
                except InterfaceError:
                    traceback.print_exc()
                    print('restarting worker')
                    self.thread = threading.Thread(target=self.runner)
                    self.thread.daemon = True
                    self.thread.start()
                    return
                except Exception as e:
                    traceback.print_exc()
                    if forward_exceptions and async_task.ack and async_task.on_result:
                        from proto_socket_django import FPSReceiverError
                        _deliver(async_task.on_result, FPSReceiverError(format_exception(e)))
                    continue
                if async_task.on_result:
                    _deliver(async_task.on_result, result)
            except Exception:
                # See SyncWorker.runner: the loop must survive everything.
                traceback.print_exc()
