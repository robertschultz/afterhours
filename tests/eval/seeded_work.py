"""Schedule authored worker completions against the fixture deck clock."""

from heapq import heappop, heappush
from itertools import count
from types import SimpleNamespace


WORK_SECONDS = {
    'hyphy-curated-opening': 0,
    'hyphy-curator-artist-relations': .24,
    'hyphy-engine-hyphy-curator-refill': .48,
    'hyphy-engine-native-archive-refill': .60,
}
DECODE_SECONDS = 2.4
DECODE_POLL_SLICE = .12


def policy():
    return {'kind':'scheduled-v1','workerSeconds':dict(WORK_SECONDS),
            'controlSeconds':0,
            'decodeServiceSeconds':DECODE_SECONDS,'decodePollSliceSeconds':DECODE_POLL_SLICE}


class FixtureWorkSchedule:
    """Run one scenario's real worker callbacks at explicit fixture boundaries."""

    def __init__(self, clock):
        self.clock = clock
        self.pending = []
        self.sequence = count()

    @property
    def next_ready_at(self):
        return self.pending[0][0] if self.pending else None

    def thread(self, *, target, args=(), kwargs=None, daemon=False, name=None):
        # The unnamed Engine and DJ Agent control jobs run at the next
        # checkpoint. No native operation is interrupted or time-shifted.
        delay = WORK_SECONDS[name] if name is not None else 0
        return FixtureJob(self,target,args,kwargs or {},delay)

    @staticmethod
    def cache_comparison_thread(*, target, name, daemon=False):
        if name != 'opening-variety-cache':
            raise ValueError('Unsupported fixture cache worker.')
        # This optional operation immediately waits for its CPU-only ranking.
        return SimpleNamespace(start=target)

    def complete_ready(self):
        while self.pending and self.pending[0][0] <= self.clock()+1e-9:
            _, _, job = heappop(self.pending)
            job.finish()


class FixtureJob:
    def __init__(self, schedule, target, args, kwargs, delay):
        self.schedule = schedule
        self.target, self.args, self.kwargs = target, args, kwargs
        self.delay = delay
        self.started = False
        self.done = False

    def start(self):
        if self.started:
            raise RuntimeError('A fixture worker can be started once.')
        self.started = True
        ready_at = self.schedule.clock() + self.delay
        heappush(self.schedule.pending,(ready_at,next(self.schedule.sequence),self))

    def is_alive(self):
        return self.started and not self.done

    def finish(self):
        try:
            self.target(*self.args,**self.kwargs)
        finally:
            self.done = True
