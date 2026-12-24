"""One physical provider slot; timeouts never release late worker capacity."""

import threading
import queue
import time


class Cancelled(Exception):
    pass


class Ticket:
    def __init__(self, generation, expires=None, timeout=20):
        self.generation = generation
        self.expires = expires
        self.deadline = time.monotonic() + timeout
        self.cancelled = threading.Event()
        self.dispatched = False
        self.authority = None

    def check(self):
        now = time.monotonic()
        if self.cancelled.is_set() or now >= self.deadline or (
                self.expires is not None and now >= self.expires):
            raise Cancelled("Authority changed or operation deadline expired")

    def effect(self):
        self.check()
        if self.authority:self.authority()
        self.check()
        # Once crossed, cancellation cannot prove that a native call had no effect.
        self.dispatched = True


class Work:
    """`events` is the native event source this thread owns, if any: `wait`
    blocks until an event or `wake`, and `pump` handles one bounded batch."""

    def __init__(self, post, setup=lambda: None, events=None):
        self.post = post
        self.active = None
        self.stopped = False
        # One admitted item, plus the end marker.
        self.queue = queue.Queue(maxsize=2)
        self.setup = setup
        self.events = events
        self.thread = None

    def submit(self, ticket, run, complete):
        # Admission and completion are owned by the coordinator thread.
        if self.active is not None or self.stopped:
            return False
        self.active = ticket
        if self.thread is None:
            self.thread = threading.Thread(target=self.worker, daemon=True, name="mc-provider")
            self.thread.start()
        self.put((ticket, run, complete))
        return True

    def put(self, item):
        # Queue first: a wake before the worker waits is kept by the source.
        self.queue.put_nowait(item)
        if self.events:
            self.events.wake()

    def next(self):
        if self.events is None:
            return self.queue.get()
        self.events.pump()  # Events that arrived during the last call.
        while True:
            try:
                return self.queue.get_nowait()
            except queue.Empty:
                self.events.wait()
            self.events.pump()
            # Under constant native events, handle one batch per interval.
            try:
                return self.queue.get(timeout=.02)
            except queue.Empty:
                pass

    def worker(self):
        setup_error = None
        try:
            self.setup()
        except Exception as failure:
            setup_error = failure
        while True:
            item = self.next()
            if item is None:
                return
            ticket, run, complete = item
            try:
                if setup_error:
                    raise setup_error
                value, error = run(ticket), None
            except Exception as failure:
                value, error = None, failure

            def done(value=value, error=error, complete=complete):
                self.active = None
                complete(value, error)
                return False
            self.post(done)

    def cancel(self):
        if self.active:
            self.active.cancelled.set()

    def stop(self):
        """Cancel, then end the thread once its current call has returned."""
        self.cancel()
        if not self.stopped:
            self.stopped = True
            if self.thread is not None:
                self.put(None)
