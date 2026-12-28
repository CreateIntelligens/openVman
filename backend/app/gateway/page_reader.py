"""Read pictures and scanned pages with Gemini.

讀不到就報錯，不退到 OCR：同一批型錄頁 Tesseract 會把 1.5 讀成 15、16.4 讀成 164，
錯的規格存進知識庫比上傳失敗更糟。
"""

from __future__ import annotations

import base64
import io
import logging
import math
import re
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx

from app.auth.project_gemini_credentials import resolve_gemini_credential
from app.providers.project_gemini_tts import GOOGLE_API_BASE, google_error_type
from app.upstream_guard import knob
from app.usage_ledger_client import record_usage_event

logger = logging.getLogger("gateway.page_reader")

# 沒有文字的頁要明講。空白回覆分不出是「這頁沒字」還是「模型漏讀」。
_NO_TEXT = "［本頁沒有文字］"
_PLAIN_UNITS = "數字和單位用一般文字寫，例如 5MΩ、m³/min、45°，不要用 LaTeX 或 $ 符號。"
PAGE_PROMPT = (
    "這是文件掃描出來的一頁。把頁面上的文字完整抄成 Markdown，照閱讀順序，"
    "標題用 #，表格用 Markdown 表格。只抄看得到的字，不翻譯、不改寫、不補充、不摘要；"
    "型號、數字、單位逐字照抄。看不清楚的地方寫［看不清楚］，不要猜。"
    f"整頁都沒有文字（例如只有照片）就只輸出 {_NO_TEXT}。只輸出內容，不要加說明。" + _PLAIN_UNITS
)
IMAGE_PROMPT = (
    "用繁體中文說明這張圖片。圖上有文字時，先把文字完整逐字抄下來，"
    "型號、數字、單位不可改動，看不清楚的寫［看不清楚］，不要猜；"
    "再用一到三句話說明畫面裡的人、物、場景。只輸出內容，不要加開場白。" + _PLAIN_UNITS
)

# 2026-12-28 拿 339 個數字的一頁各讀幾次：2400 加預設解析度每次漏 27～34 個；3200 加 HIGH 多半漏 0～1 個，
# 5 次裡有 1 次漏 26 個。
_MAX_SIDE = 3200
_RESOLUTION = "MEDIA_RESOLUTION_HIGH"
_SHORT_ANSWER = 200
# 只略過純色頁；淡色字的頁明暗差也很小，寧可多問一次。
_BLANK_CONTRAST = 2
_SHORT_RETRIES = 2
_BUSY_WAITS = (1.0, 4.0)
_MAX_OUTPUT_TOKENS = 16384
_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_FENCE = re.compile(r"\A```[a-zA-Z]*\n(.*?)\n?```\Z", re.DOTALL)


# 提示詞講了，表格裡的單位有時還是寫成 LaTeX；留著會搜不到，也會被念出來。
_MATH = re.compile(r"\$([^$\n]{1,80})\$")
_MATH_SIGNS = {
    r"\Omega": "Ω", r"\mu": "μ", r"\circ": "°", r"\times": "×", r"\pm": "±",
    r"\phi": "φ", r"\Phi": "Φ", r"\leq": "≤", r"\geq": "≥", r"\le": "≤", r"\ge": "≥",
    r"\sim": "~", r"\%": "%", r"\,": " ", r"\ ": " ",
}


def _plain_math(match: re.Match[str]) -> str:
    text = re.sub(r"\\(?:text|mathrm)\{([^{}]*)\}", r"\1", match.group(1))
    for sign, plain in _MATH_SIGNS.items():
        text = re.sub(re.escape(sign) + r"(?![a-zA-Z])", plain, text)
    text = re.sub(r"\^\{?°\}?", "°", text)
    text = re.sub(r"\^\{?([23])\}?", lambda m: "²³"[int(m.group(1)) - 2], text)
    # 還有沒認得的指令，或本來就不是公式（例如價格），原樣留著，不要改錯。
    if re.search(r"[\\{}^_]", text) or text == match.group(1):
        return match.group(0)
    return text.strip()


class PageReadError(RuntimeError):
    """A picture or page could not be read."""


def _jpeg(image: Any) -> bytes:
    """One format and a bounded size, whatever was uploaded."""
    from PIL import ImageOps

    picture = ImageOps.exif_transpose(image)
    if picture.mode in ("RGBA", "LA", "P"):
        # 透明底直接轉 RGB 會變黑，黑字就看不見了。
        from PIL import Image

        picture = picture.convert("RGBA")
        paper = Image.new("RGB", picture.size, "white")
        paper.paste(picture, mask=picture.getchannel("A"))
        picture = paper
    picture = picture.convert("RGB")
    picture.thumbnail((_MAX_SIDE, _MAX_SIDE))
    buffer = io.BytesIO()
    picture.save(buffer, "JPEG", quality=92)
    return buffer.getvalue()


def _ask_gemini(
    jpeg: bytes, prompt: str, *, cfg: Any, api_key: str, project_id: str,
    deadline: float = math.inf,
) -> str:
    """Gemini's answer for one picture; an empty string means it saw nothing."""
    model = cfg.document_reader_model
    started = time.monotonic()
    if started >= deadline:
        raise PageReadError("超過讀取時限")
    request = {
        "url": f"{GOOGLE_API_BASE}/{model}:generateContent",
        "headers": {"x-goog-api-key": api_key},
        "json": {
            "contents": [{"role": "user", "parts": [
                {"inlineData": {
                    "mimeType": "image/jpeg",
                    "data": base64.b64encode(jpeg).decode("ascii"),
                }},
                {"text": prompt},
            ]}],
            "generationConfig": {
                "temperature": 0, "maxOutputTokens": _MAX_OUTPUT_TOKENS,
                "mediaResolution": _RESOLUTION,
            },
        },
        "timeout": min(knob(cfg, "document_reader_timeout_seconds"), deadline - started),
    }
    try:
        response = httpx.post(**request)
        for wait in _BUSY_WAITS:
            remaining = deadline - time.monotonic() - wait
            if response.status_code not in _RETRY_STATUS or remaining <= 0:
                break
            request["timeout"] = min(request["timeout"], remaining)
            time.sleep(wait)
            response = httpx.post(**request)
    except httpx.HTTPError as exc:
        # 傳輸錯誤的訊息可能帶出請求內容，只留類別；from None 斷開鏈結。
        raise PageReadError(f"Gemini request failed: {type(exc).__name__}") from None
    if response.status_code >= 400:
        raise PageReadError(
            f"Gemini HTTP {response.status_code} {google_error_type(response.content)}".strip()
        )

    body = response.json()
    usage = body.get("usageMetadata") or {}
    record_usage_event(
        provider="gemini", model=model, kind="document_read",
        unit_type="tokens", units=0,
        latency_ms=(time.monotonic() - started) * 1000,
        scope={"project_id": project_id} if project_id else None,
        input_tokens=int(usage.get("promptTokenCount") or 0),
        output_tokens=int(usage.get("candidatesTokenCount") or 0)
        + int(usage.get("thoughtsTokenCount") or 0),
    )
    candidates = body.get("candidates") or []
    reason = candidates[0].get("finishReason", "") if candidates else "NO_CANDIDATE"
    # 被截斷或擋下的內容不完整，當成讀到了會悄悄少一段。
    if reason != "STOP":
        raise PageReadError(f"Gemini stopped early: {reason}")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(part.get("text", "") for part in parts if not part.get("thought")).strip()
    fenced = _FENCE.match(text)
    return _MATH.sub(_plain_math, fenced.group(1).strip() if fenced else text)


def _gemini_key(project_id: str) -> str:
    try:
        credential = resolve_gemini_credential(project_id or None)
    except Exception as exc:  # noqa: BLE001 - HTTPException 不該從讀圖這層漏出去
        raise PageReadError(f"Gemini key unavailable: {type(exc).__name__}") from exc
    if not credential.configured:
        raise PageReadError("沒有設定 Gemini 金鑰，無法讀圖")
    return credential.api_key


def _read(jpeg: bytes, prompt: str, *, trace_id: str, **ask: Any) -> str:
    """The fullest answer; a suspiciously short one is asked for again.

    2026-12-28 拿型錄最密的一頁讀 16 次，有 2 次整頁只回一個數字，finishReason 照樣是
    STOP。真的沒幾個字的頁會多付一次，換掉「少了一頁卻沒人知道」。
    """
    best = _ask_gemini(jpeg, prompt, **ask)
    for _ in range(_SHORT_RETRIES):
        if len(best) >= _SHORT_ANSWER or best == _NO_TEXT:
            break
        logger.info("page_reader_short_answer trace_id=%s chars=%d", trace_id, len(best))
        best = max(best, _ask_gemini(jpeg, prompt, **ask), key=len)
    if not best:
        raise PageReadError("Gemini returned nothing for the page")
    return "" if best == _NO_TEXT else best


def read_image(file_path: str, *, trace_id: str, cfg: Any, project_id: str = "") -> str:
    """The text on a picture and what it shows."""
    from PIL import Image

    with Image.open(file_path) as image:
        jpeg = _jpeg(image)
    # 說明一張圖本來就只有幾句話，不用拿長度判斷有沒有讀完。
    text = _ask_gemini(
        jpeg, IMAGE_PROMPT, cfg=cfg, api_key=_gemini_key(project_id), project_id=project_id,
    )
    if not text:
        raise PageReadError("Gemini returned nothing for the picture")
    logger.info("image_read trace_id=%s chars=%d", trace_id, len(text))
    return text


def read_scanned_pdf(
    file_path: str, *, trace_id: str, cfg: Any, project_id: str = "",
    pages: Callable[[str], Any] | None = None,
) -> str | None:
    """Markdown of a PDF that has scanned pages, or ``None`` when it has none.

    只有沒有文字層的頁才看圖；其餘頁照用原檔的文字，不讓模型重抄本來就正確的數字。
    任何一頁讀不出來就整份失敗：少一頁的文件存進知識庫，沒有人會發現。
    """
    if pages is None:
        import pdf_inspector

        pages = pdf_inspector.extract_pages_markdown
    found = pages(file_path).pages
    scanned = [page.page for page in found if page.needs_ocr]
    if not scanned:
        return None
    limit = int(knob(cfg, "document_reader_max_pages"))
    if len(scanned) > limit:
        raise PageReadError(
            f"這份 PDF 有 {len(scanned)} 頁是掃描圖，一次最多 {limit} 頁，請分成幾份上傳"
        )

    texts = {page.page: page.markdown for page in found}
    try:
        texts.update(_read_pages(
            file_path, scanned, trace_id=trace_id, cfg=cfg, project_id=project_id,
        ))
    except PageReadError:
        raise
    except Exception as exc:
        # 已經知道有掃描頁，不能退回 Docling：它不看圖，會少掉這些頁還顯示成功。
        raise PageReadError(f"掃描頁讀取失敗（{type(exc).__name__}: {exc}）") from exc
    return "\n\n".join(texts[key].strip() for key in sorted(texts) if texts[key].strip())


def _read_pages(
    file_path: str, scanned: list[int], *, trace_id: str, cfg: Any, project_id: str,
) -> dict[int, str]:
    """The text of the given pages, by page index."""
    import pypdfium2 as pdfium
    from docling.utils.locks import pypdfium2_lock

    texts: dict[int, str] = {}
    api_key = ""
    workers = int(knob(cfg, "document_reader_concurrency"))
    started = time.monotonic()
    deadline = started + knob(cfg, "document_reader_total_seconds")

    def one(job: tuple[int, bytes]) -> tuple[int, str]:
        index, jpeg = job
        try:
            return index, _read(
                jpeg, PAGE_PROMPT, trace_id=f"{trace_id}-p{index + 1}",
                cfg=cfg, api_key=api_key, project_id=project_id, deadline=deadline,
            )
        except PageReadError as exc:
            raise PageReadError(f"PDF 第 {index + 1} 頁是掃描圖，讀不出文字（{exc}）") from exc

    with pypdfium2_lock:
        document = pdfium.PdfDocument(file_path)
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            # 一次只畫一批，上百頁的圖不會同時佔記憶體。
            for start in range(0, len(scanned), workers):
                # 前面的代理到時間就斷線，再讀下去只是替沒人收的結果付費。
                if time.monotonic() > deadline:
                    raise PageReadError(
                        f"掃描頁太多，時間內只讀完 {start}／{len(scanned)} 頁，請分成幾份上傳"
                    )
                batch = []
                for index in scanned[start:start + workers]:
                    # PDFium 整個程序只能一次一個呼叫，別的上傳和 Docling 也在用，共用 Docling 那把鎖。
                    with pypdfium2_lock:
                        page = document[index]
                        scale = _MAX_SIDE / max(page.get_size())
                        picture = page.render(scale=scale).to_pil().copy()
                    darkest, lightest = picture.convert("L").getextrema()
                    # 空白頁不必花錢問，問了也只會得到一句「看不清楚」。
                    if lightest - darkest > _BLANK_CONTRAST:
                        batch.append((index, _jpeg(picture)))
                # 空白頁不需要金鑰，真的有頁要讀才去拿。
                if batch and not api_key:
                    api_key = _gemini_key(project_id)
                texts.update(pool.map(one, batch))
    finally:
        with pypdfium2_lock:
            document.close()

    logger.info(
        "scanned_pdf_read trace_id=%s file=%s scanned=%d seconds=%.1f",
        trace_id, Path(file_path).name, len(scanned),
        time.monotonic() - started,
    )
    return texts
