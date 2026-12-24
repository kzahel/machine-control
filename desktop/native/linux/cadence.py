"""Pace of the resident's safety checks: fast while used, slow while idle.

One coordinator timer runs every check. A request, an operator command or a
native session event makes it fast; ten seconds after the last use it slows
down. A request that arrives while idle waits until every check has run again,
so it is never served from an idle observation.
"""
import time
import traceback


class Cadence:
    FAST = .25
    IDLE = 10.0
    LINGER = 10.0
    # A silent provider must not hold a request. Its facts then count as lost.
    SETTLE = 2.5
    # How long an observation stays valid when only idle checks renew it.
    IDLE_LIFETIME = IDLE + 5

    def __init__(self, scheduler, *, in_use, check, answered, woke, settle):
        self.scheduler = scheduler
        self.in_use = in_use          # work that has not ended yet
        self.check = check            # check(fast): start the due checks
        self.answered = answered      # answered(since): every check ran after it
        self.woke = woke              # idle ended: start every check now
        self.settle = settle          # settle(since): drop facts not observed since
        self.fast_until = float('-inf')
        self.woken = 0.0
        self.settled = False
        self.waiting = []
        self.timer = None
        self.stopped = False

    @property
    def polling(self):
        return time.monotonic() < self.fast_until

    def lifetime(self, strict):
        """How old an observation may be. Idle ages apply only until the first
        checks after waking have answered, and nothing is admitted before that."""
        return strict if self.settled else self.IDLE_LIFETIME

    def keep_fast(self):
        if self.stopped:
            return
        now = time.monotonic()
        idle = now >= self.fast_until
        self.fast_until = now + self.LINGER
        if idle:
            self.woken = now
            # Unfinished work never gets the relaxed idle ages.
            self.settled = bool(self.in_use())
            self.schedule()
            self.run(self.woke)

    def fresh(self, callback, *, use=True):
        """Run `callback` on current observations: now while in use, or once
        the checks started by waking have answered. Order is preserved.
        With `use` false it wakes idle checks but does not prolong fast ones."""
        if use or not self.polling:
            self.keep_fast()
        if self.settled and not self.waiting:
            callback()
        else:
            self.waiting.append(callback)

    def observed(self):
        """An observation arrived."""
        if self.polling and not self.settled and self.answered(self.woken):
            self.finish()

    def finish(self):
        # Also reached by silence: whatever did not answer must be forgotten
        # before a request that waited can act on it.
        self.settled = True
        self.run(lambda: self.settle(self.woken))
        # A callback may add another; keep running them in arrival order.
        while self.waiting and not self.stopped:
            self.run(self.waiting[0])
            del self.waiting[:1]

    @staticmethod
    def run(callback):
        # One failed check or request must not strand the requests waiting.
        try:
            callback()
        except Exception:
            traceback.print_exc()

    def schedule(self):
        if self.timer is not None:
            self.scheduler.remove(self.timer)
        self.timer = None if self.stopped else self.scheduler.timer(
            int((self.FAST if self.polling else self.IDLE) * 1000), self.tick)

    def tick(self):
        self.timer = None
        if self.stopped:
            return False
        try:
            if self.waiting or self.in_use():
                self.keep_fast()
            fast = self.polling
            if not fast:
                self.settled = False
            self.run(lambda: self.check(fast))
            if fast and not self.settled and (self.answered(self.woken)
                    or time.monotonic() - self.woken >= self.SETTLE):
                self.finish()
        finally:
            self.schedule()
        return False

    def stop(self):
        self.stopped = True
        self.waiting.clear()
        self.schedule()
