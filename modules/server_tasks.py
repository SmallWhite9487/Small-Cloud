import time
from dataclasses import dataclass, field
from threading import Lock, get_ident


@dataclass
class Task:
    ip: str
    operation: str
    filename: str
    thread: int
    sent: int = 0
    total: int = 0


@dataclass
class TaskGroup:
    requests: list[tuple[str, str]] = field(default_factory=list)
    threads: set[int] = field(default_factory=set)
    sent: int = 0
    total: int = 0
    speed: float = 0


@dataclass
class Rate:
    since: float
    written: int = 0
    speed: float = 0

    def sample(self, now):
        elapsed = now - self.since
        if elapsed >= 0.5:
            self.speed = self.written / elapsed
            self.written = 0
            self.since = now
        return self.speed


class ServerTasks:
    def __init__(self):
        self._lock = Lock()
        self._active = {}
        self._rates = {}

    def start(self, ip, operation, filename=""):
        token = object()
        with self._lock:
            self._active[token] = Task(ip, operation, filename, get_ident())
        return token

    def begin_transfer(self, token, total):
        with self._lock:
            task = self._active[token]
            task.total = total
            self._rates.setdefault(task.ip, Rate(time.monotonic()))

    def advance(self, token, size):
        with self._lock:
            task = self._active[token]
            task.sent += size
            rate = self._rates[task.ip]
            rate.written += size
            rate.sample(time.monotonic())

    def finish(self, token):
        with self._lock:
            task = self._active.pop(token, None)
            if task and not any(t.ip == task.ip and t.operation == "file" for t in self._active.values()):
                self._rates.pop(task.ip, None)

    def snapshot(self):
        groups = {}
        with self._lock:
            now = time.monotonic()
            for task in self._active.values():
                group = groups.setdefault(task.ip, TaskGroup())
                group.requests.append((task.operation, task.filename))
                group.threads.add(task.thread)
                group.sent += task.sent
                group.total += task.total
            for ip, rate in self._rates.items():
                groups[ip].speed = rate.sample(now)
        return groups
