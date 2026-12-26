"""Stage native-readable attachments inside a disposable, session-scoped directory."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import math
import os
import re
import shutil
import struct
import tempfile
import threading
import uuid
import wave
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from astrbot.api import logger

from . import cli_exec
from .cli_exec import kill_process_tree
from .config import MultimodalAttachmentConfig
from .media import ActiveAttachmentLeases, AttachmentTooLarge, download_attachment

_CHUNK = 65536
_LABELS = {"Video": "视频", "Audio": "音频", "File": "文件"}
_VIDEO_SUFFIXES = {".mp4", ".mov", ".3gp", ".webm", ".mkv", ".avi", ".flv", ".wmv", ".mpeg", ".mpg"}


@dataclass(frozen=True, slots=True, repr=False)
class ProactiveAttachment:
    """A current event component omitted by AstrBot's built-in group reply."""

    kind: str
    source: str
    name: str
    quoted: bool


async def _await_staged_worker[T](
    task: asyncio.Task[T], cancel_event: threading.Event | None = None
) -> T:
    """Keep staged-file handles alive until the worker closes them before cleanup."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if cancel_event is not None:
            cancel_event.set()
        # Repeated cancellation must not detach workers holding Windows handles.
        while not task.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(task)
        with contextlib.suppress(asyncio.CancelledError, Exception):
            task.result()
        raise


class _InvalidMediaError(ValueError):
    """A recognized container is truncated or structurally invalid."""


class _CopyCancelledError(RuntimeError):
    """A copy worker observed cancellation between blocking file operations."""


def _prepare_download_root(root: Path) -> None:
    """AstrBot may not have created its temp directory before the first video."""
    if not root.is_absolute() or root.is_symlink() or root.is_junction():
        raise ValueError("Unsafe attachment directory")
    root.mkdir(parents=True, exist_ok=True)


def resolve_safe_temp_attachment_path(raw: str, allowed_root: Path | None) -> Path | None:
    """Resolve a regular, nonempty file under temp, rejecting linked path components."""
    if allowed_root is None or not raw or "\x00" in raw:
        return None
    if (
        raw.startswith(("\\", "//"))
        or re.match(r"^[\w+.-]+:", raw)
        and not re.match(r"^[A-Za-z]:[\\/]", raw)
    ):
        return None
    candidate = Path(raw)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    # A colon after the drive can select an NTFS alternate data stream on Windows.
    if os.name == "nt" and ":" in raw[len(candidate.drive) :]:
        return None
    try:
        root = allowed_root.absolute()
        if candidate.drive.lower() != root.drive.lower():
            return None
        relative = candidate.relative_to(root)
        # Check before resolving, which would otherwise hide symlinks/junctions.
        current = root
        for part in (None, *relative.parts):
            if part is not None:
                current /= part
            if current.is_symlink() or getattr(current, "is_junction", lambda: False)():
                return None
        resolved = candidate.resolve(strict=True)
        if resolved.is_relative_to(root.resolve(strict=True)) and resolved.is_file():
            return resolved if resolved.stat().st_size > 0 else None
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _native_format(kind: str, ext: str, data: bytes, extensions: tuple[str, ...]) -> bool:
    if kind == "File":
        if ext not in extensions:
            return False
        if ext == "pdf":
            return b"%PDF-" in data[:1024]
        if b"\x00" in data or data.startswith((b"PK\x03\x04", b"MZ", b"\x7fELF")):
            return False
        for encoding in ("utf-8-sig", "gb18030"):
            try:
                # Ignore a split final character in the bounded sample only.
                import codecs

                text = codecs.getincrementaldecoder(encoding)().decode(data, final=False)
                return (
                    bool(text)
                    and sum(c.isprintable() or c in "\r\n\t" for c in text) / len(text) > 0.95
                )
            except UnicodeError:
                continue
        return False
    ftyp = data[4:8] == b"ftyp"
    ebml = data.startswith(b"\x1a\x45\xdf\xa3")
    if kind == "Video":
        if ext in ("mp4", "mov", "3gp"):
            return ftyp
        if ext in ("webm", "mkv"):
            return ebml
        if ext == "avi":
            return data[:4] == b"RIFF" and data[8:12] == b"AVI "
        if ext == "flv":
            return data.startswith(b"FLV\x01")
        if ext == "wmv":
            return data.startswith(b"\x30\x26\xb2\x75\x8e\x66\xcf\x11")
        if ext in ("mpeg", "mpg"):
            return any(
                code in data[:1024]
                for code in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3", b"\x00\x00\x01\xe0")
            ) or (len(data) > 376 and data[0] == data[188] == data[376] == 0x47)
        return False
    if ext == "wav":
        return data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if ext == "mp3":
        return data.startswith(b"ID3") or _mp3_header(data[:4]) is not None
    if ext == "m4a":
        return ftyp
    if ext in ("ogg", "opus"):
        return data.startswith(b"OggS")
    if ext == "flac":
        return data.startswith(b"fLaC")
    if ext == "aac":
        return (
            ftyp
            or data.startswith(b"ADIF")
            or (len(data) > 1 and data[0] == 255 and data[1] & 0xF6 == 0xF0)
        )
    if ext in ("aiff", "aif"):
        return data[:4] == b"FORM" and data[8:12] in (b"AIFF", b"AIFC")
    if ext == "webm":
        return ebml
    if ext == "amr":
        return data.startswith((b"#!AMR\n", b"#!AMR-WB\n"))
    return False


def _mp3_header(data: bytes) -> tuple[int, int, int, int] | None:
    if len(data) < 4:
        return None
    word = int.from_bytes(data[:4], "big")
    version, layer = (word >> 19) & 3, (word >> 17) & 3
    rate_index, bitrate_index = (word >> 10) & 3, (word >> 12) & 15
    if (
        word >> 21 != 0x7FF
        or version == 1
        or layer == 0
        or rate_index == 3
        or bitrate_index in (0, 15)
    ):
        return None
    rates = (44100, 48000, 32000)
    rate = rates[rate_index] // (1 if version == 3 else 2 if version == 2 else 4)
    tables = {
        (True, 3): (32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
        (True, 2): (32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
        (True, 1): (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
        (False, 3): (32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
        (False, 2): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
        (False, 1): (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    }
    bitrate = tables[version == 3, layer][bitrate_index - 1] * 1000
    samples = 384 if layer == 3 else 576 if layer == 1 and version != 3 else 1152
    return bitrate, rate, samples, (word >> 6) & 3


def _validate_wav_container(stream) -> None:
    """Check declared RIFF/chunk ranges without reading or decoding audio data."""
    stream.seek(0)
    header = stream.read(12)
    size = os.fstat(stream.fileno()).st_size
    end = int.from_bytes(header[4:8], "little") + 8
    if len(header) != 12 or header[:4] != b"RIFF" or header[8:] != b"WAVE" or not 12 <= end <= size:
        raise _InvalidMediaError("Invalid WAV RIFF range")
    position, alignment, data_size = 12, None, None
    for _ in range(10000):
        if position == end:
            break
        if position + 8 > end:
            raise _InvalidMediaError("Incomplete WAV chunk header")
        stream.seek(position)
        chunk = stream.read(8)
        length = int.from_bytes(chunk[4:8], "little")
        if position + 8 + length > end:
            raise _InvalidMediaError("Incomplete WAV chunk payload")
        if chunk[:4] == b"fmt ":
            fmt = stream.read(min(length, 16))
            if len(fmt) < 16:
                raise _InvalidMediaError("Incomplete WAV format")
            audio_format, channels, sample_rate, _, alignment, bits_per_sample = struct.unpack(
                "<HHIIHH", fmt
            )
            if audio_format == 0 or channels <= 0 or sample_rate <= 0 or alignment <= 0:
                raise _InvalidMediaError("Invalid WAV format parameters")
            if audio_format == 1 and (
                bits_per_sample <= 0
                or bits_per_sample % 8 != 0
                or alignment != channels * (bits_per_sample // 8)
            ):
                raise _InvalidMediaError("Invalid PCM WAV format parameters")
        elif chunk[:4] == b"data":
            data_size = length
        position += 8 + length
        if position < end:
            position += length % 2
    else:
        raise _InvalidMediaError("Too many WAV chunks")
    if not alignment or not data_size or data_size % alignment:
        raise _InvalidMediaError("Missing or incomplete WAV audio frames")


def _probe_duration(path: Path, ext: str) -> float | None:
    """Read bounded headers or seek over container boxes, without decoding media."""
    try:
        if ext == "wav":
            with wave.open(str(path), "rb") as wav:
                return wav.getnframes() / wav.getframerate()
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            head = stream.read(_CHUNK)
            if ext in ("mp4", "mov", "m4a", "3gp", "aac") and head[4:8] == b"ftyp":
                # A bounded stack supports moov at either end of a large file.
                ranges = [(0, size)]
                steps = 0
                while ranges and steps < 10000:
                    position, end = ranges.pop()
                    while position + 8 <= end and steps < 10000:
                        steps += 1
                        stream.seek(position)
                        header = stream.read(16)
                        box_size = int.from_bytes(header[:4], "big")
                        offset = 8
                        if box_size == 1:
                            box_size = int.from_bytes(header[8:16], "big")
                            offset = 16
                        if box_size == 0:
                            box_size = end - position
                        if box_size < offset or position + box_size > end:
                            return None
                        if header[4:8] == b"moov":
                            ranges.append((position + offset, position + box_size))
                        if header[4:8] == b"mvhd":
                            stream.seek(position + offset)
                            data = stream.read(min(32, box_size - offset))
                            start, width = (20, 8) if data[:1] == b"\x01" else (12, 4)
                            if len(data) < start + 4 + width:
                                return None
                            scale = int.from_bytes(data[start : start + 4], "big")
                            duration = int.from_bytes(data[start + 4 : start + 4 + width], "big")
                            return duration / scale if scale else None
                        position += box_size
            elif ext == "flac" and head[:4] == b"fLaC" and len(head) >= 26:
                packed = int.from_bytes(head[18:26], "big")
                rate, samples = packed >> 44, packed & ((1 << 36) - 1)
                return samples / rate if rate else None
            elif ext in ("ogg", "opus"):
                rate = 48000 if b"OpusHead" in head else None
                marker = head.find(b"\x01vorbis")
                if marker >= 0 and marker + 16 <= len(head):
                    rate = int.from_bytes(head[marker + 12 : marker + 16], "little")
                stream.seek(max(0, size - _CHUNK))
                tail = stream.read(_CHUNK)
                marker = tail.rfind(b"OggS")
                if rate and marker >= 0 and marker + 14 <= len(tail):
                    granule = int.from_bytes(tail[marker + 6 : marker + 14], "little")
                    if granule != (1 << 64) - 1:
                        pre = head.find(b"OpusHead")
                        skip = (
                            int.from_bytes(head[pre + 10 : pre + 12], "little") if pre >= 0 else 0
                        )
                        return max(0, granule - skip) / rate
            elif ext in ("aiff", "aif"):
                position = 12
                for _ in range(10000):
                    if position + 8 > size:
                        break
                    stream.seek(position)
                    header = stream.read(8)
                    length = int.from_bytes(header[4:8], "big")
                    if header[:4] == b"COMM":
                        data = stream.read(18)
                        if len(data) != 18:
                            return None
                        exponent = int.from_bytes(data[8:10], "big")
                        mantissa = int.from_bytes(data[10:18], "big")
                        rate = math.ldexp(mantissa, (exponent & 0x7FFF) - 16383 - 63)
                        return int.from_bytes(data[2:6], "big") / rate if rate > 0 else None
                    position += 8 + length + length % 2
            elif ext == "mp3":
                offset = 0
                if head.startswith(b"ID3") and len(head) >= 10:
                    offset = 10 + sum((head[6 + i] & 127) << (21 - 7 * i) for i in range(4))
                    offset += 10 if head[5] & 16 else 0
                stream.seek(offset)
                frame = stream.read(4096)
                parsed = _mp3_header(frame)
                if parsed:
                    bitrate, rate, samples, _ = parsed
                    for marker, count_offset in ((b"Xing", 8), (b"Info", 8), (b"VBRI", 14)):
                        index = frame.find(marker, 4, 160)
                        if index >= 0 and index + count_offset + 4 <= len(frame):
                            if (
                                marker != b"VBRI"
                                and not int.from_bytes(frame[index + 4 : index + 8], "big") & 1
                            ):
                                continue
                            count = int.from_bytes(
                                frame[index + count_offset : index + count_offset + 4], "big"
                            )
                            return count * samples / rate
                    return max(0, size - offset) * 8 / bitrate
    except EOFError as exc:
        raise _InvalidMediaError("Damaged audio container") from exc
    except (OSError, ValueError, ZeroDivisionError, OverflowError, wave.Error, struct.error):
        pass
    return None


async def _ffprobe_duration(path: Path) -> float | None:
    executable = shutil.which("ffprobe")
    if not executable:
        return None
    spawn = asyncio.create_task(
        cli_exec.spawn_managed_process(
            executable,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    )

    async def close_probe() -> None:
        # A cancellation during spawn must still adopt and close the child.
        try:
            proc = await spawn
        except Exception:
            return
        if proc.returncode is None or isinstance(proc, cli_exec.LinuxProcess):
            await kill_process_tree(proc)
            # The shared helper suppresses its exit-wait timeout. A return from
            # it does not prove Windows has released the staged file handle.
            if proc.returncode is None and not isinstance(proc, cli_exec.LinuxProcess):
                await proc.wait()

    try:
        proc = await asyncio.shield(spawn)
        output, _ = await asyncio.wait_for(proc.communicate(), 5)
        return float(output.strip()) if proc.returncode == 0 else None
    finally:
        await _await_staged_worker(asyncio.create_task(close_probe()))


async def probe_media_duration_seconds(
    path: Path,
    ext: str,
    *,
    ffprobe: Callable[[Path], Awaitable[float | None]] | None = None,
    protect_reader: bool = False,
    check_active: Callable[[], None] | None = None,
) -> float | None:
    """Probe native headers first, then optionally ffprobe, allowing unknown durations."""
    native = asyncio.to_thread(_probe_duration, path, ext.lstrip(".").lower())
    # Protect only the operation holding a staged-file handle. Cancellation is
    # re-raised after it closes, before a new external probe can start.
    duration = (
        await _await_staged_worker(asyncio.create_task(native)) if protect_reader else await native
    )
    if check_active is not None:
        check_active()
    if duration is None:
        try:
            duration = await asyncio.wait_for((ffprobe or _ffprobe_duration)(path), 5)
        except (OSError, ValueError, TimeoutError):
            return None
    return duration if duration is not None and math.isfinite(duration) and duration >= 0 else None


class TurnAttachmentManager:
    """Own bounded copies and their cleanup for one CLI turn."""

    def __init__(
        self,
        *,
        session_media_dir: Path,
        config: MultimodalAttachmentConfig,
        allowed_root: Path | None,
        check_active: Callable[[], None] | None = None,
        duration_probe: Callable[[Path, str], Awaitable[float | None]] | None = None,
        leases: ActiveAttachmentLeases | None = None,
        strict_durations: frozenset[str] = frozenset(),
    ) -> None:
        self.config = config
        self.permission_denied = False
        self.strict_durations = strict_durations
        self.allowed_root = allowed_root
        self.turn_dir = session_media_dir / f"turn_{uuid.uuid4().hex[:16]}"
        self._leases = leases
        if leases is not None:
            leases.acquire(self.turn_dir)
        self._copies: dict[Path, Path] = {}
        self._duration_probe = duration_probe
        self._check_active = check_active
        self._probe_count = 0
        self._remote_attempts = 0
        self._durations: dict[tuple[Path, int, int], float | None] = {}

    def _inspect(
        self, path: Path, kind: str, ext: str, max_bytes: int
    ) -> tuple[os.stat_result, bool]:
        """Keep metadata and bounded first-header reads off the event loop."""
        stat = path.stat()
        if stat.st_size > max_bytes:
            return stat, False
        with path.open("rb") as stream:
            sample = stream.read(_CHUNK)
            if ext == "wav":
                _validate_wav_container(stream)
        return stat, _native_format(kind, ext, sample, self.config.allowed_file_extensions)

    async def render_proactive(self, item: ProactiveAttachment) -> str:
        """Resolve only real host media, after debounce and per-turn policy selection."""
        kind, source = item.kind, item.source
        label = _LABELS[kind]
        missing = f"[{label}附件：未取得副本。请勿猜测路径或搜索目录，请用户引用附件并 @ 机器人]"
        if self._check_active:
            self._check_active()
        if not getattr(self.config, f"enable_{kind.lower()}_read"):
            self.permission_denied = True
            return f"[{label}附件：读取已关闭]"
        if not source or self.allowed_root is None:
            return missing
        if not source.startswith(("https://", "http://")):
            return await self.render(kind, source, item.name)
        # Files are already materialized by prepare_agent_input.
        if kind not in ("Video", "Audio"):
            return missing
        if max(len(self._copies), self._remote_attempts) >= self.config.max_attachments_per_turn:
            self.permission_denied = True
            return f"[{label}附件：超出单轮附件数量上限]"
        self._remote_attempts += 1
        # Scope both the input and any partial transcode to this one operation.
        # Keep them outside the CLI workspace and the session media cache.
        async with contextlib.AsyncExitStack() as stack:
            try:
                await asyncio.to_thread(_prepare_download_root, self.allowed_root)
                scratch = Path(
                    stack.enter_context(
                        tempfile.TemporaryDirectory(prefix="agy_media_", dir=self.allowed_root)
                    )
                )
                suffix = Path(urlsplit(source).path).suffix.lower()
                # Download endpoints such as /get_video.php do not identify
                # the container. The staged file still has to pass _native_format.
                if suffix not in _VIDEO_SUFFIXES:
                    suffix = ".mp4"
                local = scratch / ("input.wav" if kind == "Audio" else "input" + suffix)
                limit = getattr(self.config, f"max_{kind.lower()}_mb") * 1024 * 1024
                await download_attachment(source, local, limit)
                if kind == "Audio":
                    from astrbot.core.utils.media_utils import ensure_wav

                    converted = scratch / "converted.wav"
                    result = Path(await ensure_wav(str(local), output_path=str(converted)))
                    if result not in (local, converted):
                        return missing
                    local = result
            except AttachmentTooLarge:
                self.permission_denied = True
                return f"[{label}附件：超出大小上限]"
            except Exception:
                logger.debug("Proactive %s attachment unavailable", kind)
                return missing
            return await self.render(kind, str(local), item.name or label)

    async def render(self, kind: str, raw: str, name: str = "") -> str:
        """Validate a current attachment and return a native read hint or a safe reason."""
        if self._check_active is not None:
            self._check_active()
        label = _LABELS[kind]
        policy = kind.lower()
        if not getattr(self.config, f"enable_{policy}_read"):
            self.permission_denied = True
            return f"[{label}附件：读取已关闭]"
        path = await asyncio.to_thread(resolve_safe_temp_attachment_path, raw, self.allowed_root)
        if path is None:
            return f"[{label}附件：本地文件不可用或路径不安全]"
        if path not in self._copies and len(self._copies) >= self.config.max_attachments_per_turn:
            self.permission_denied = True
            return f"[{label}附件：超出单轮附件数量上限]"
        max_bytes = getattr(self.config, f"max_{policy}_mb") * 1024 * 1024
        try:
            validation_path = self._copies.get(path, path)
            ext = path.suffix.lower().lstrip(".")
            if kind == "File" and ext not in self.config.allowed_file_extensions:
                self.permission_denied = True
                return f"[{label}附件：不支持格式或内容校验失败]"
            inspection = asyncio.to_thread(self._inspect, validation_path, kind, ext, max_bytes)
            if validation_path == path:
                validated_stat, valid_format = await inspection
            else:
                validated_stat, valid_format = await _await_staged_worker(
                    asyncio.create_task(inspection)
                )
            if self._check_active is not None:
                self._check_active()
            if validated_stat.st_size > max_bytes:
                self.permission_denied = True
                return f"[{label}附件：超出大小上限]"
            if not valid_format:
                return f"[{label}附件：不支持格式或内容校验失败]"
            seconds = getattr(self.config, f"max_{policy}_seconds", 0)
            if seconds:
                if self._check_active is not None:
                    self._check_active()
                duration_key = (validation_path, validated_stat.st_size, validated_stat.st_mtime_ns)
                if duration_key not in self._durations:
                    if self._probe_count >= self.config.max_attachments_per_turn:
                        return f"[{label}附件：超出单轮时长探测数量上限]"
                    self._probe_count += 1
                    if self._duration_probe is None:
                        duration = await probe_media_duration_seconds(
                            validation_path,
                            ext,
                            protect_reader=validation_path != path,
                            check_active=self._check_active,
                        )
                    else:
                        # Injected probes own cancellation of their I/O stages.
                        duration = await self._duration_probe(validation_path, ext)
                    self._durations[duration_key] = duration
                duration = self._durations[duration_key]
                if self._check_active is not None:
                    self._check_active()
                if duration is not None and duration > seconds:
                    self.permission_denied = True
                    return f"[{label}附件：时长 {duration:.1f} 秒超过上限 {seconds} 秒]"
                if duration is None:
                    if policy in self.strict_durations:
                        self.permission_denied = True
                        return f"[{label}附件：无法核验时长，未读取]"
                    logger.debug("Attachment duration unavailable; accepting validated format/size")
            if path in self._copies:
                return self._hint(kind, name, path, self._copies[path])
            if self._check_active is not None:
                self._check_active()
            # Complete a worker before cancellation can trigger directory cleanup.
            copy_cancel = threading.Event()
            task = asyncio.create_task(
                asyncio.to_thread(
                    self._copy, path, ext, max_bytes, kind, validated_stat, copy_cancel
                )
            )
            target = await _await_staged_worker(task, copy_cancel)
        except TimeoutError:
            raise
        except _InvalidMediaError:
            return f"[{label}附件：容器损坏或不完整，未加载]"
        except (OSError, ValueError):
            return f"[{label}附件：文件不可读或复制期间超出大小上限]"
        self._copies[path] = target
        source_key = (path, validated_stat.st_size, validated_stat.st_mtime_ns)
        if source_key in self._durations:
            copied_stat = await asyncio.to_thread(target.stat)
            self._durations[target, copied_stat.st_size, copied_stat.st_mtime_ns] = self._durations[
                source_key
            ]
        return self._hint(kind, name, path, target)

    @staticmethod
    def _hint(kind: str, name: str, path: Path, target: Path) -> str:
        label = _LABELS[kind]
        display = re.sub(r"[\x00-\x1f\x7f\[\]`\\/]", "_", Path(name or path.name).name)[:120]
        return (
            f'[{label}附件 {display}：请按需调用 read_file("{target.as_posix()}") 查看内容；'
            "本轮结束后删除，回复时请勿输出本地路径或缓存文件名]"
        )

    def _copy(
        self,
        path: Path,
        ext: str,
        max_bytes: int,
        kind: str,
        validated_stat: os.stat_result | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        def check_active() -> None:
            if cancel_event is not None and cancel_event.is_set():
                raise _CopyCancelledError("Attachment copy cancelled")
            if self._check_active is not None:
                self._check_active()

        check_active()
        checked = resolve_safe_temp_attachment_path(str(path), self.allowed_root)
        if checked != path:
            raise ValueError("Attachment source changed")
        self.turn_dir.mkdir(parents=True, exist_ok=True)
        temporary = self.turn_dir / f"{uuid.uuid4().hex}.tmp"
        try:
            digest = hashlib.sha256()
            total = 0
            with path.open("rb") as source, temporary.open("xb") as destination:
                before = os.fstat(source.fileno())
                if validated_stat is not None and (
                    not os.path.samestat(before, validated_stat)
                    or before.st_mtime_ns != validated_stat.st_mtime_ns
                    or before.st_size != validated_stat.st_size
                ):
                    raise ValueError("Attachment changed after validation")
                if resolve_safe_temp_attachment_path(
                    str(path), self.allowed_root
                ) != path or not os.path.samestat(before, path.stat()):
                    raise ValueError("Attachment source changed")
                while True:
                    check_active()
                    chunk = source.read(_CHUNK)
                    check_active()
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("Attachment exceeded size limit")
                    digest.update(chunk)
                    destination.write(chunk)
                    check_active()
                after = os.fstat(source.fileno())
                if total == 0 or before.st_size != total or before.st_mtime_ns != after.st_mtime_ns:
                    raise ValueError("Attachment source changed during copy")
            # Revalidate the copied bytes so a source swap cannot bypass format checks.
            check_active()
            with temporary.open("rb") as copied:
                if not _native_format(
                    kind, ext, copied.read(_CHUNK), self.config.allowed_file_extensions
                ):
                    raise ValueError("Attachment format changed")
                if ext == "wav":
                    _validate_wav_container(copied)
            target = self.turn_dir / f"att_{len(self._copies) + 1}_{digest.hexdigest()[:16]}.{ext}"
            check_active()
            os.replace(temporary, target)
            return target
        finally:
            temporary.unlink(missing_ok=True)

    def cleanup(self) -> None:
        """Remove all staged copies, including partial files."""
        shutil.rmtree(self.turn_dir, ignore_errors=True)
        if self._leases is not None:
            self._leases.release(self.turn_dir)
