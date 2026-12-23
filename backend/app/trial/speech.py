"""Turn a visitor's recording into a short WAV before any recognizer sees it.

瀏覽器錄出來的容器各不相同（iPhone 是 mp4、Chrome 是 webm），而且 webm 的標頭沒有長度，
所以不看檔名、Content-Type 與標頭：整段解碼後照實際的取樣數算秒數。
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import tempfile
import wave
from array import array
from contextlib import suppress
from pathlib import Path

from .errors import TrialError

logger = logging.getLogger("backend.trial")

_SAMPLE_RATE = 16_000
_BYTES_PER_SECOND = _SAMPLE_RATE * 2
# 惡意檔案由 CPU 時間擋；等待時間放寬，容器剛重啟而硬碟又忙時，光載入 ffmpeg 就要十幾秒。
_CPU_SECONDS = 10
_TIMEOUT_SECONDS = 30
# 頁面到時間才按停，計時器會晚一點；多錄的這點不算超過。
_GRACE_SECONDS = 2
_MIN_SECONDS = 0.3
# 麥克風靜音時送來的是全 0 或極小的雜訊（滿刻度 32768），送去辨識只會得到編出來的字。
_SILENT_PEAK = 100
# 陌生人的檔案：只開這幾種容器與編碼，其他解析器都不讓它碰到。
_DECODERS = "opus,libopus,vorbis,aac,pcm_s16le,pcm_s24le,pcm_f32le"
# 每個 process 同時最多解兩段，不跟正式客戶搶 CPU。
_slots = asyncio.Semaphore(2)
# 錄音只放記憶體：正式站是機械硬碟，忙的時候光刪一個暫存檔就量到 1.3 秒。
_MEMORY_DIR = "/dev/shm"
# 剩不到這麼多就改用硬碟：錄音加解出來的聲音最多約 4 MB，要留給同時進來的幾段。
_MEMORY_SPARE_BYTES = 32 * 1024 * 1024
# ffmpeg 要載入兩百多個檔案，久沒用會被系統清出記憶體，下一位訪客得等硬碟重讀（量到 2～11 秒）。
KEEP_LOADED_SECONDS = 240.0


def scratch() -> tempfile.TemporaryDirectory[str]:
    """A folder for one recording, in memory when /dev/shm has room for it."""
    usable = (
        os.access(_MEMORY_DIR, os.W_OK)
        and shutil.disk_usage(_MEMORY_DIR).free >= _MEMORY_SPARE_BYTES
    )
    return tempfile.TemporaryDirectory(
        prefix="trial-speech-", dir=_MEMORY_DIR if usable else None,
    )


async def keep_decoder_loaded(interval: float = KEEP_LOADED_SECONDS) -> None:
    """Decode a short clip now and then so a visitor never waits for ffmpeg to load."""
    # 跟瀏覽器錄的一樣是 webm／Opus，走到的解碼程式才會相同。
    sample = Path(__file__).with_name("warm_up.webm").read_bytes()
    while True:
        try:
            with scratch() as folder:
                await write_clip(sample, Path(folder), max_seconds=1)
        except Exception as exc:  # noqa: BLE001 - 只是預熱，失敗就等下一輪
            logger.warning("trial_speech_warm_up_failed error=%s", type(exc).__name__)
        await asyncio.sleep(interval)


def _container(content: bytes) -> str:
    """The ffmpeg demuxer for this recording, from its first bytes."""
    if content.startswith(b"\x1aE\xdf\xa3"):
        return "matroska"
    if content[4:8] == b"ftyp":
        return "mov"
    if content.startswith(b"OggS"):
        return "ogg"
    if content.startswith(b"RIFF") and content[8:12] == b"WAVE":
        return "wav"
    raise TrialError("UNSUPPORTED_AUDIO")


async def write_clip(content: bytes, folder: Path, *, max_seconds: int) -> tuple[Path, float]:
    """Decode the recording to a 16 kHz mono WAV in ``folder``; returns it with its length."""
    if not content:
        raise TrialError("NO_SPEECH")
    demuxer = _container(content)
    source = folder / "recording"
    await asyncio.to_thread(source.write_bytes, content)
    # 多解一秒就停：看得出超過，又不會把一個小檔案解成好幾小時的聲音。
    pcm = await _decode(source, demuxer, max_seconds + _GRACE_SECONDS + 1)
    seconds = len(pcm) / _BYTES_PER_SECOND
    if seconds > max_seconds + _GRACE_SECONDS:
        raise TrialError("SPEECH_TOO_LONG", f"一次最多說 {max_seconds} 秒，請分段說。")
    if seconds < _MIN_SECONDS or _is_silent(pcm):
        raise TrialError("NO_SPEECH")
    clip = folder / "speech.wav"
    await asyncio.to_thread(_write_wav, clip, pcm)
    return clip, seconds


async def _decode(source: Path, demuxer: str, seconds: int) -> bytes:
    async with _slots:
        process = await asyncio.create_subprocess_exec(
            "prlimit", "--as=1073741824", f"--cpu={_CPU_SECONDS}", "--core=0",
            "ffmpeg", "-nostdin", "-loglevel", "quiet", "-threads", "1",
            "-protocol_whitelist", "file", "-codec_whitelist", _DECODERS,
            "-f", demuxer, "-i", str(source),
            "-map", "0:a:0", "-t", str(seconds),
            "-ac", "1", "-ar", str(_SAMPLE_RATE), "-f", "s16le", "pipe:1",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            cwd=source.parent,
            env={"PATH": os.environ.get("PATH", os.defpath), "LANG": "C.UTF-8"},
            start_new_session=True,
        )
        try:
            pcm, _ = await asyncio.wait_for(process.communicate(), _TIMEOUT_SECONDS)
        except TimeoutError as exc:
            # 主機太忙，不是錄音的問題。
            logger.warning("trial_speech_decode_timeout container=%s", demuxer)
            raise TrialError("SPEECH_UNAVAILABLE") from exc
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()
    if process.returncode != 0:
        logger.warning(
            "trial_speech_decode_failed exit=%s container=%s", process.returncode, demuxer,
        )
        raise TrialError("UNSUPPORTED_AUDIO")
    return pcm


def _is_silent(pcm: bytes) -> bool:
    samples = array("h", pcm)
    return max(max(samples), -min(samples)) < _SILENT_PEAK


def _write_wav(path: Path, pcm: bytes) -> None:
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(_SAMPLE_RATE)
        output.writeframes(pcm)
