"""Discovery (step W5; services design, 3.2): the clusters that the uplink
reaches, and whether each one answers.

Every 10 s the gcs asks each cluster's gateway for "/", through the uplink, as
a drone's upload goes. Any HTTP answer counts, even 404: the gateway is there.
A closed connection (the uplink could not reach the gateway), or no answer in
2 s, counts as down.
"""

import asyncio
import time
from typing import Any, Callable, Dict, Sequence, Tuple
from urllib.parse import urlsplit


class Clusters:
    def __init__(
        self,
        urls: Sequence[Tuple[str, str]],
        period: float = 10.0,
        timeout: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.urls = dict(urls)
        self.period = period
        self.timeout = timeout
        self.clock = clock
        self._answers: Dict[str, Tuple[bool, float]] = {}  # name -> (answers, when)

    async def probe(self, url: str) -> bool:
        parts = urlsplit(url)
        host, port = parts.hostname or "", parts.port or 80
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), self.timeout
            )
        except (OSError, asyncio.TimeoutError):
            return False
        try:
            writer.write(f"GET / HTTP/1.0\r\nHost: {host}\r\n\r\n".encode())
            await writer.drain()
            line = await asyncio.wait_for(reader.readline(), self.timeout)
            return line.startswith(b"HTTP/")
        except (OSError, asyncio.TimeoutError):
            return False
        finally:
            writer.close()

    async def check(self) -> None:
        names = list(self.urls)
        answers = await asyncio.gather(*(self.probe(self.urls[n]) for n in names))
        now = self.clock()
        for name, answer in zip(names, answers):
            self._answers[name] = (answer, now)

    async def run(self) -> None:
        while True:
            await self.check()
            await asyncio.sleep(self.period)

    def view(self) -> Dict[str, Dict[str, Any]]:
        """{cluster: {"url", "answers", "checked"}}: "checked" is seconds ago;
        both are null before the first check."""
        now = self.clock()
        view = {}
        for name, url in self.urls.items():
            answer = self._answers.get(name)
            view[name] = {
                "url": url,
                "answers": None if answer is None else answer[0],
                "checked": None if answer is None else round(now - answer[1], 1),
            }
        return view
