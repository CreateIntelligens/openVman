"""Check a visitor's file and turn it into Markdown outside this process."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import tempfile
import zipfile
from contextlib import suppress
from pathlib import Path

from app.utils.document_checks import check_zip_archive
from app.utils.upload import UploadLimitError, UploadTooLargeError

from .convert_worker import EXIT_NO_TEXT, EXIT_TOO_LONG, EXIT_UNSUPPORTED
from .errors import TrialError

logger = logging.getLogger("backend.trial")

TRIAL_SUFFIXES = (".doc", ".docx", ".md")
_OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
_WORKER = Path(__file__).with_name("convert_worker.py")
_TIMEOUT_SECONDS = 30
_MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
_MAX_ENTRIES = 2000
_FILENAME_MAX_CHARS = 120
# 每個 process 同時最多轉兩份：轉檔吃滿一顆 CPU，不能讓上傳佔住所有核心。
_slots = asyncio.Semaphore(2)

_EXIT_CODES = {
    EXIT_NO_TEXT: "NO_TEXT",
    EXIT_TOO_LONG: "FILE_TOO_LARGE",
    EXIT_UNSUPPORTED: "UNSUPPORTED_FILE",
}


# 被訊號終止（負值）或解析器自己丟例外（1）是檔案造成的；其他代碼是轉檔器沒跑起來。
_CRASHED_ON_FILE = 1


def _worker_env() -> dict[str, str]:
    """Only what the interpreter needs; none of the service's secrets."""
    env = {"PATH": os.defpath, "LANG": "C.UTF-8", "RAYON_NUM_THREADS": "1"}
    # 有些 Python 的 libpython 不在預設路徑，少了這個連直譯器都起不來。
    if library_path := os.environ.get("LD_LIBRARY_PATH"):
        env["LD_LIBRARY_PATH"] = library_path
    return env


def _utf16(name: str) -> bytes:
    return name.encode("utf-16-le")


def clean_filename(filename: str) -> str:
    """The name shown back to the visitor and in the admin page; never used as a path."""
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(char for char in base if char.isprintable()).strip()
    suffix = Path(name).suffix
    return name if len(name) <= _FILENAME_MAX_CHARS else (
        name[: _FILENAME_MAX_CHARS - len(suffix) - 1] + "…" + suffix
    )


def check_file(filename: str, content: bytes) -> str:
    """Return the suffix once both the name and the content match one of the three formats."""
    suffix = Path(filename).suffix.lower()
    if suffix not in TRIAL_SUFFIXES:
        raise TrialError("UNSUPPORTED_FILE")
    if not content.strip():
        raise TrialError("NO_TEXT")
    if suffix == ".doc":
        # OLE 容器也可能是 xls、ppt 或 msi；Word 的一定有 WordDocument 這個串流。
        if not content.startswith(_OLE_MAGIC) or _utf16("WordDocument") not in content:
            raise TrialError(
                "UNSUPPORTED_FILE", "檔案內容不是 Word 文件，請另存為 .docx 後再上傳。",
            )
    elif suffix == ".docx":
        _check_docx(content)
    return suffix


def _check_docx(content: bytes) -> None:
    if content.startswith(_OLE_MAGIC) and _utf16("EncryptedPackage") in content:
        raise TrialError("NO_TEXT", "檔案有設密碼，請移除密碼後再上傳。")
    if not content.startswith(b"PK\x03\x04"):
        raise TrialError("UNSUPPORTED_FILE", "檔案內容不是 .docx 文件。")
    with tempfile.SpooledTemporaryFile(max_size=len(content) + 1) as handle:
        handle.write(content)
        handle.seek(0)
        try:
            check_zip_archive(
                handle, max_uncompressed_bytes=_MAX_UNCOMPRESSED_BYTES, max_entries=_MAX_ENTRIES,
            )
            handle.seek(0)
            with zipfile.ZipFile(handle) as archive:
                names = set(archive.namelist())
        except UploadLimitError as exc:
            too_large = isinstance(exc, UploadTooLargeError)
            raise TrialError("FILE_TOO_LARGE" if too_large else "UNSUPPORTED_FILE") from exc
        except (zipfile.BadZipFile, OSError, ValueError) as exc:
            raise TrialError("UNSUPPORTED_FILE", "檔案內容不是 .docx 文件。") from exc
    if not {"[Content_Types].xml", "word/document.xml"} <= names:
        raise TrialError("UNSUPPORTED_FILE", "檔案內容不是 .docx 文件。")


async def convert(
    content: bytes, suffix: str, *, max_chars: int, max_sentences: int,
) -> str:
    """Run the converter in its own process group; a crash or hang only costs this upload."""
    async with _slots:
        with tempfile.TemporaryDirectory(prefix="trial-") as folder:
            source = Path(folder, f"input{suffix}")
            target = Path(folder, "output.md")
            await asyncio.to_thread(source.write_bytes, content)
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-I", str(_WORKER),
                str(source), str(target), suffix, str(max_chars), str(max_sentences),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                cwd=folder,
                env=_worker_env(),
                start_new_session=True,
            )
            try:
                code = await asyncio.wait_for(process.wait(), _TIMEOUT_SECONDS)
            except TimeoutError as exc:
                raise TrialError("UNSUPPORTED_FILE", "檔案太複雜，無法處理。") from exc
            finally:
                if process.returncode is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
            if code == 0:
                return await asyncio.to_thread(target.read_text, encoding="utf-8")
            if code == EXIT_TOO_LONG:
                raise TrialError("FILE_TOO_LARGE", "文件的文字太多，請縮短後再上傳。")
            if code in _EXIT_CODES:
                raise TrialError(_EXIT_CODES[code])
            if code < 0 or code == _CRASHED_ON_FILE:
                logger.warning("trial_converter_crashed exit=%s suffix=%s", code, suffix)
                raise TrialError("UNSUPPORTED_FILE", "檔案太複雜，無法處理。")
            # 不能怪訪客的檔案，也不能沒人知道。
            logger.error("trial_converter_unavailable exit=%s", code)
            raise TrialError("PROCESSING_FAILED")
