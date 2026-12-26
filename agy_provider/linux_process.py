"""Own one Linux session until its group is stopped and its leader is reaped."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess

from astrbot.api import logger

_POLL_SECONDS = 0.1
_TERM_GRACE = 0.08
_STOP_TIMEOUT = 2.0


class LinuxProcess:
    """Stream subset used by AGY. Only this object may waitpid the Popen child.

    The asyncio child watcher would reap the leader before group cleanup. Keep it
    waitable instead, including after unexpected exits while a warm session idles.
    No group number is used after reap, even if the pool keeps the handle for hours.
    stdin supports write/drain/close/is_closing. Its FlowControlMixin does not
    implement wait_closed(). Join process cleanup with await proc.wait() instead.
    """

    def __init__(self, child: subprocess.Popen):
        self._child = child
        self.pid = child.pid
        self.returncode: int | None = None
        self.stdin: asyncio.StreamWriter | None = None
        self.stdout: asyncio.StreamReader | None = None
        self.stderr: asyncio.StreamReader | None = None
        self._loop = asyncio.get_running_loop()
        self._done = self._loop.create_future()
        self._pidfd: int | None = None
        self._poll: asyncio.TimerHandle | None = None
        self._escalate: asyncio.TimerHandle | None = None
        self._killed = False
        self._readers: list[asyncio.ReadTransport] = []

    @classmethod
    async def spawn(cls, *argv, limit=65536, **kwargs):
        child = subprocess.Popen(argv, start_new_session=True, bufsize=0, **kwargs)
        proc = cls(child)
        proc._watch()
        try:
            for name in ("stdout", "stderr"):
                pipe = getattr(child, name)
                if pipe is None:
                    continue
                reader = asyncio.StreamReader(limit=limit)
                protocol = asyncio.StreamReaderProtocol(reader)
                transport, _ = await proc._loop.connect_read_pipe(lambda p=protocol: p, pipe)
                proc._readers.append(transport)
                setattr(proc, name, reader)
                setattr(child, name, None)
            if child.stdin is not None:
                writer_protocol = asyncio.streams.FlowControlMixin(loop=proc._loop)
                transport, _ = await proc._loop.connect_write_pipe(
                    lambda: writer_protocol, child.stdin
                )
                child.stdin = None
                proc.stdin = asyncio.StreamWriter(transport, writer_protocol, None, proc._loop)
                if proc.returncode is not None:
                    proc.stdin.close()
            return proc
        except BaseException:
            for pipe in (child.stdin, child.stdout, child.stderr):
                if pipe is not None:
                    pipe.close()
            await proc.stop(force=True)
            raise

    def _watch(self):
        if hasattr(os, "pidfd_open"):
            try:
                self._pidfd = os.pidfd_open(self.pid)
                self._loop.add_reader(self._pidfd, self._observe)
                return
            except (OSError, NotImplementedError):
                if self._pidfd is not None:
                    os.close(self._pidfd)
                    self._pidfd = None
        # Some bundled Python builds lack pidfd_open and some containers block it.
        self._poll = self._loop.call_later(_POLL_SECONDS, self._observe)

    def _unwatch(self):
        if self._pidfd is not None:
            self._loop.remove_reader(self._pidfd)
            os.close(self._pidfd)
            self._pidfd = None
        if self._poll is not None:
            self._poll.cancel()
            self._poll = None

    def _exited(self) -> bool:
        try:
            info = os.waitid(os.P_PID, self.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if info is None or info.si_pid != self.pid:
                return False
            # Mark a dead warm handle unavailable immediately. wait() still joins
            # the entire cleanup, including the grace period for its descendants.
            self.returncode = info.si_status if info.si_code == os.CLD_EXITED else -info.si_status
            return True
        except ChildProcessError:
            # Another reaper took ownership. Never signal a potentially recycled ID.
            logger.warning("[agy] Lost child ownership before cleanup, pid=%s", self.pid)
            self._child.returncode = -1
            self._finish()
            return True

    def _observe(self):
        if self._done.done():
            return
        if not self._exited():
            if self._pidfd is None:
                self._poll = self._loop.call_later(_POLL_SECONDS, self._observe)
            return
        self._unwatch()
        if self._killed:
            self._finish()
        else:
            self.terminate()

    def _signal_group(self, sig):
        if self.pid <= 1 or self.pid == os.getpgrp():
            raise RuntimeError("Refusing to signal host process group")
        try:
            os.killpg(self.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Denial must not strand a waitable leader in an event loop callback.
            logger.warning("[agy] Permission denied sending %s to group %s", sig.name, self.pid)

    def terminate(self):
        if self._done.done() or self._killed or self._escalate is not None:
            return
        self._exited()
        if not self._done.done():
            self._signal_group(signal.SIGTERM)
            # A short bounded grace period avoids scanning /proc or trusting a
            # potentially incomplete process listing as proof that the group is empty.
            self._escalate = self._loop.call_later(_TERM_GRACE, self.kill)

    def kill(self):
        if self._done.done() or self._killed:
            return
        if self._escalate is not None:
            self._escalate.cancel()
            self._escalate = None
        exited = self._exited()
        if self._done.done():
            return
        self._signal_group(signal.SIGKILL)
        self._killed = True
        if exited:
            self._finish()

    def _finish(self):
        if self._done.done():
            return
        self._unwatch()
        if self._escalate is not None:
            self._escalate.cancel()
        if self.stdin is not None:
            self.stdin.close()
        # Called only after WNOWAIT reported exit, or ownership was lost.
        self.returncode = self._child.wait()
        self._done.set_result(self.returncode)

    async def wait(self):
        return await asyncio.shield(self._done)

    async def stop(self, *, force=False):
        """Bound shutdown, but keep observing a live child until its actual exit."""
        try:
            if force:
                self.kill()
            else:
                self.terminate()
            try:
                await asyncio.wait_for(self.wait(), _STOP_TIMEOUT)
            except TimeoutError:
                logger.warning("[agy] Timed out stopping pid=%s, still watching for exit", self.pid)
        finally:
            # A detached descendant can hold the write ends open indefinitely.
            self.close_pipes()

    def close_pipes(self):
        if self.stdin is not None:
            self.stdin.close()
        for transport in self._readers:
            transport.close()

    async def communicate(self):
        async def read(stream):
            return await stream.read() if stream is not None else None

        if self.stdin is not None:
            self.stdin.close()
        try:
            stdout, stderr, _ = await asyncio.gather(
                read(self.stdout), read(self.stderr), self.wait()
            )
            return stdout, stderr
        finally:
            self.close_pipes()
