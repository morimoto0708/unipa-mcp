"""Test doubles shared by the test modules."""

from datetime import datetime, timedelta

from notices_mcp.models import JST


class MemoryStateStore:
    """A StateStore that lives as long as the object, so passing it on imitates a restart."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.requests: list[datetime] = []

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def set(self, key: str, value: str | None) -> None:
        if value is None:
            self.values.pop(key, None)
        else:
            self.values[key] = value

    def log_request(self, at: datetime) -> None:
        self.requests.append(at)

    def requests_since(self, at: datetime) -> list[datetime]:
        return [sent for sent in self.requests if sent > at]


class FakeClock:
    """A clock that moves only when somebody sleeps."""

    def __init__(self) -> None:
        self._start = datetime(2026, 4, 1, 7, 0, tzinfo=JST)
        self.elapsed = 0.0

    def now(self) -> datetime:
        return self._start + timedelta(seconds=self.elapsed)

    def monotonic(self) -> float:
        return self.elapsed

    async def sleep(self, seconds: float) -> None:
        self.elapsed += seconds
