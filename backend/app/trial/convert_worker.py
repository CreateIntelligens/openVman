"""Turn one untrusted document into Markdown, alone in a limited process.

用法：python -I convert_worker.py <輸入檔> <輸出檔> <副檔名> <字數上限> <句數上限>
結果用結束代碼回報，輸出檔只在成功時有意義。這支不 import app：設定與密鑰都不進來。
"""

import re
import resource
import sys

EXIT_NO_TEXT = 10
EXIT_TOO_LONG = 11
EXIT_UNSUPPORTED = 12
EXIT_UNAVAILABLE = 13

_CPU_SECONDS = 20
_MEMORY_BYTES = 1024 * 1024 * 1024
_OUTPUT_BYTES = 32 * 1024 * 1024
# 跟 Brain 的切塊用同一組斷句字元，算出來的句數才是它要處理的份數。
_SENTENCE_END = re.compile(r"[。！？\n]")
_IMAGE = re.compile(r"!\[[^\]\n]{0,500}\]\([^)\n]{0,2000}\)")


def _limit() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (_CPU_SECONDS, _CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_AS, (_MEMORY_BYTES, _MEMORY_BYTES))
    resource.setrlimit(resource.RLIMIT_FSIZE, (_OUTPUT_BYTES, _OUTPUT_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _strip_comments(text: str) -> str:
    """Drop HTML comments: the index reads ``qa_metadata`` comments as links and images."""
    parts: list[str] = []
    position = 0
    while (start := text.find("<!--", position)) >= 0:
        parts.append(text[position:start])
        end = text.find("-->", start + 4)
        if end < 0:
            # 沒有結尾的註解：只拿掉開頭記號，後面的內容照留。
            parts.append(text[start + 4:].replace("<!--", ""))
            return "".join(parts)
        position = end + 3
    parts.append(text[position:])
    return "".join(parts)


def _read(source: str, suffix: str) -> str:
    if suffix == ".md":
        with open(source, "rb") as handle:
            raw = handle.read()
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            sys.exit(EXIT_UNSUPPORTED)
        if "\x00" in text:
            sys.exit(EXIT_UNSUPPORTED)
        return text

    try:
        import anydoc
    except ImportError:
        # 部署少裝套件，不是檔案的問題。
        sys.exit(EXIT_UNAVAILABLE)

    try:
        return anydoc.to_markdown(source) or ""
    except anydoc.EncryptedError:
        sys.exit(EXIT_NO_TEXT)
    except anydoc.ConvertError:
        sys.exit(EXIT_UNSUPPORTED)


def main() -> None:
    source, target, suffix, max_chars, max_sentences = sys.argv[1:6]
    _limit()
    # splitlines 也認得 \u2028 之類的換行；先統一，後面算句數與 Brain 切段才會一致。
    # 拿掉註解後，兩側剩下的字可能又拼成一個新的開頭記號；拆開它，不必反覆清到乾淨。
    text = _strip_comments(_read(source, suffix)).replace("<!--", "<! --")
    text = "\n".join(text.splitlines())
    if len(text) > int(max_chars):
        sys.exit(EXIT_TOO_LONG)
    if sum(1 for part in _SENTENCE_END.split(text) if part.strip()) > int(max_sentences):
        sys.exit(EXIT_TOO_LONG)
    # 只有圖片的檔案會轉出一串圖片標記，沒有可以回答的內容。
    if len(re.findall(r"\w", _IMAGE.sub("", text))) < 2:
        sys.exit(EXIT_NO_TEXT)
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(text)


if __name__ == "__main__":
    main()
