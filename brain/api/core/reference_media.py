"""Which retrieved picture, if any, a reply shows — chosen by the decision chain.

原本直接顯示距離最近那筆引用的圖：問題本身不需要查知識庫時（「我聽不懂，請一步一步說明」），
最近的那筆也只是勉強沾邊，常常是型錄封面。改成把這輪檢索到、附圖的前幾筆交給決策模型，
請它選出最能回答問題的一筆，都沒有就不顯示。決策關閉、失敗或沒有候選時回 None，
呼叫端照原本的方式顯示。

專案可以只在使用者問到特定項目時附連結（kb_settings.links_only_when_specific）：同一次決策
多問一題，判定是籠統的問題（「污水泵有哪些」）就只留圖片。

使用者要求「再看剛剛那張圖」時（每輪決策的 wants_previous_picture），這段對話最近顯示過的
幾張圖連同當時的問題也放進候選；這類問句通常不查知識庫，只看這一輪的檢索結果會選不到。
"""

from __future__ import annotations

import contextvars
import json
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from config import get_settings

logger = logging.getLogger("core.reference_media")

_MAX_CANDIDATES = 5
_MAX_EARLIER_PICTURES = 3
_CANDIDATE_CHARS = 300
_NONE = "none"
_MAX_CONVERSATION_MESSAGES = 4
_CONVERSATION_CHARS = 300

# 使用者說「那它幾馬力」時要看前文才知道是哪一項；只打「EG」時要看到查到的題目，模型才知道那是型號，
# 所以這題另外帶最近幾則對話與候選題目。79 句標註（2026-12-24，Clef，中英西，27 句沒用來調整）：
# 門檻 0.5 全對；不帶候選題目時「EG」「BUFFALO」這類只有型號的會漏。
_SPECIFIC_QUESTION: dict[str, Any] = {
    "type": "noul",
    "instructions": (
        "Is the user asking about one particular item: a named product, series or model (a bare code or name "
        "counts), or about reaching the company's staff or getting a quote? A follow-up about the item just "
        "discussed counts. Answer no for a whole category or whether it is sold, which item to choose, "
        "a comparison, general knowledge, company background or small talk."
    ),
}
_SPECIFIC_MIN_PROBABILITY = 0.5
_ITEM_NAME_CHARS = 80


def _retrieved_rows(tool_steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for step in tool_steps:
        if not isinstance(step, dict) or step.get("name") != "search_knowledge":
            continue
        result = step.get("result")
        try:
            data = (json.loads(result) if isinstance(result, str) else result or {}).get("data") or {}
        except (json.JSONDecodeError, AttributeError):
            continue
        rows.extend(row for row in data.get("results") or [] if isinstance(row, dict))
    return rows


def _attachment(row: dict[str, Any]) -> dict[str, str]:
    return {key: value for key in ("image_id", "url") if (value := str(row.get(key) or "").strip())}


def media_candidates(tool_steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Retrieved knowledge rows that carry a picture or a link, closest first, one per question.

    只有網址的 QA 也要經過選擇：不放進候選的話，回答會退回最近那筆引用的網址，
    問天氣也可能附上產品型錄的連結（VH-468）。
    """
    rows = [row for row in _retrieved_rows(tool_steps) if _attachment(row)]
    rows.sort(key=lambda row: float(row.get("_distance", 999.0)))
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        key = str(row.get("chunk_id") or row.get("text") or "")
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            "image_id": str(row.get("image_id") or "").strip(),
            "url": str(row.get("url") or "").strip(),
            "text": str(row.get("text") or ""),
        })
        if len(candidates) == _MAX_CANDIDATES:
            break
    return candidates


def earlier_pictures(prior_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pictures this conversation already showed, newest first, with the question that brought them."""
    pictures: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index in range(len(prior_messages) - 1, -1, -1):
        message = prior_messages[index]
        metadata = message.get("metadata") if isinstance(message, dict) else None
        if message.get("role") != "assistant" or not isinstance(metadata, dict):
            continue
        image_id = str(metadata.get("image_id") or "").strip()
        if not image_id or image_id in seen:
            continue
        seen.add(image_id)
        question = next(
            (
                str(earlier.get("content") or "")
                for earlier in reversed(prior_messages[:index])
                if earlier.get("role") == "user"
            ),
            "",
        )
        # 「剛剛那張」通常指最近一張，寫明順序決策才分得出幾張舊圖。
        when = "most recently" if not pictures else f"{len(pictures) + 1} pictures ago"
        pictures.append({
            "image_id": image_id,
            "url": str(metadata.get("url") or "").strip(),
            "text": f"Picture shown {when} in this conversation, when the user asked: {question[:200]}",
        })
        if len(pictures) == _MAX_EARLIER_PICTURES:
            break
    return pictures


def recent_conversation(prior_messages: list[dict[str, Any]]) -> str:
    """The last few user and assistant messages, for telling what "it" refers to."""
    lines = [
        f"{message['role']}: {str(message.get('content') or '')[:_CONVERSATION_CHARS]}"
        for message in prior_messages
        if isinstance(message, dict) and message.get("role") in ("user", "assistant")
    ]
    return "\n".join(lines[-_MAX_CONVERSATION_MESSAGES:])


def _tapped_attachment(user_text: str, tool_steps: list[dict[str, Any]], project_id: str) -> dict[str, str] | None:
    """The tapped quick question's own picture and link (``{}`` when it has none), or None for any other turn."""
    from knowledge.qa_tapped import tapped_question

    tapped = tapped_question(user_text, project_id)
    if tapped is None:
        return None
    return next((
        _attachment(row) for row in _retrieved_rows(tool_steps)
        if row.get("path") == tapped.source_path
        and _item_name(str(row.get("text") or ""), limit=None).partition("：")[2].strip() == tapped.question
    ), None)


def _item_name(text: str, limit: int | None = _ITEM_NAME_CHARS) -> str:
    """The question or heading line of a retrieved chunk; its first line only names the file."""
    lines = [line for line in text.strip().split("\n") if not line.startswith("主題：")]
    return lines[0][:limit] if lines else ""


def _attachment_confidence(
    answer: dict[str, Any], candidates: list[dict[str, Any]], picked: dict[str, Any],
) -> float:
    """How sure the model is of the attachment, whichever of its questions it picked.

    只問「EDW」時候選常是同一系列的三題，圖和連結都一樣，信心會分散到各題而全部不附。
    """
    probabilities = answer.get("probabilities") or {}
    same = sum(
        float(probabilities.get(f"c{index}") or 0)
        for index, candidate in enumerate(candidates)
        if (candidate["image_id"], candidate["url"]) == (picked["image_id"], picked["url"])
    )
    return max(float(answer.get("confidence") or 0), same)


def _without_decision(tool_steps: list[dict[str, Any]], conversation: str | None) -> dict[str, str] | None:
    """What to show when nothing was decided: the closest row, without its link where links need a reason."""
    if conversation is None:
        return None
    closest = next(iter(media_candidates(tool_steps)), None)
    if closest is None:
        return None
    return {"image_id": closest["image_id"]} if closest["image_id"] else {}


def choose_reference_media(
    user_text: str,
    tool_steps: list[dict[str, Any]],
    earlier: list[dict[str, Any]] | None = None,
    conversation: str | None = None,
    project_id: str = "default",
) -> dict[str, str] | None:
    """The picture and link to show (``{}`` for none), or None to fall back to the closest citation.

    ``conversation`` is set, possibly to an empty string, where the project shows links only for a
    question about one particular item; None attaches the chosen row's link every time.
    """
    settings = get_settings()
    if not getattr(settings, "chat_reference_media_decision_enabled", True):
        return _without_decision(tool_steps, conversation)
    # 剛剛顯示過的圖排前面：使用者要的就是那幾張，檢索到的新圖只是備選。
    retrieved = media_candidates(tool_steps)
    earlier_ids = {picture["image_id"] for picture in earlier or ()}
    candidates = [*(earlier or ()), *(c for c in retrieved if c["image_id"] not in earlier_ids)]
    if not candidates or not user_text.strip():
        return None
    if (tapped := _tapped_attachment(user_text, tool_steps, project_id)) is not None:
        return tapped

    criteria = {
        f"c{index}": candidate["text"][:_CANDIDATE_CHARS].replace("\n", " ")
        for index, candidate in enumerate(candidates)
    }
    criteria[_NONE] = "None of these answers the user's question."
    questions = {"pick": {
        "type": "choice",
        "instructions": "Which reference item best answers the user's question?",
        "criteria": criteria,
    }}
    evidence: dict[str, Any] = {"user_question": user_text[:500]}
    if conversation is not None:
        questions["specific"] = _SPECIFIC_QUESTION
        evidence["knowledge_base_items"] = [_item_name(candidate["text"]) for candidate in candidates]
        if conversation:
            evidence["earlier_conversation"] = conversation
    try:
        from core.decision_router import decide

        answers = decide(
            evidence,
            questions,
            timeout=float(getattr(settings, "chat_reference_media_timeout_seconds", 1.0)),
            per_hop_timeout=float(getattr(settings, "turn_decisions_hop_timeout_seconds", 0.8)),
            purpose="reference_media",
        ).answers
        answer = answers["pick"]
    except Exception as exc:  # 決策掛掉不影響回答，照原本顯示最近那筆
        logger.warning("reference media decision unavailable error_type=%s", type(exc).__name__)
        return _without_decision(tool_steps, conversation)

    choice = answer.get("choice")
    # Clef 沒把握時仍會硬選一筆（信心 0.08～0.5），選對的多在 0.6 以上。
    min_confidence = float(getattr(settings, "chat_reference_media_min_confidence", 0.6))
    if choice == _NONE:
        return {}
    picked = candidates[int(str(choice)[1:])]
    if _attachment_confidence(answer, candidates, picked) < min_confidence:
        return {}
    media: dict[str, str] = {}
    if picked.get("image_id"):
        media["image_id"] = picked["image_id"]
    if picked.get("url") and (
        conversation is None
        or float((answers.get("specific") or {}).get("noul") or 0) >= _SPECIFIC_MIN_PROBABILITY
    ):
        media["url"] = picked["url"]
    return media


class ReplyMediaChoice:
    """Pick the reply picture in the background as soon as retrieval results exist.

    選圖只需要問題與檢索結果，跟模型寫回答同時進行；查完知識庫就開始選，
    之後的工具輪若帶來不同的附圖候選就重選一次，收尾時拿最後一次的結果。
    """

    def __init__(
        self,
        user_text: str,
        earlier: list[dict[str, Any]] | None = None,
        conversation: str | None = None,
        project_id: str = "default",
    ) -> None:
        self._user_text = user_text
        self._project_id = project_id
        self._conversation = conversation
        self._earlier = list(earlier or ())
        self._key: tuple[str, ...] | None = None
        self._future: Future[dict[str, str] | None] | None = None
        self._lock = threading.Lock()
        # 要看之前的圖時不必等工具輪：候選已經在手上，先開始選，與模型寫回答並行。
        if self._earlier:
            self.on_tool_round([])

    def on_tool_round(self, tool_steps: list[dict[str, Any]]) -> None:
        key = self._candidate_key(tool_steps)
        if not key:
            return
        with self._lock:
            if key == self._key:
                return
            self._key = key
            # 帶著目前的 usage scope 與工具 context，決策用量才記在這一輪名下。
            context = contextvars.copy_context()
            self._future = _executor.submit(
                context.run, choose_reference_media, self._user_text, list(tool_steps), self._earlier,
                self._conversation, self._project_id,
            )

    def result(self, tool_steps: list[dict[str, Any]]) -> dict[str, str] | None:
        with self._lock:
            future = self._future if self._key == self._candidate_key(tool_steps) else None
        if future is None:
            return choose_reference_media(self._user_text, tool_steps, self._earlier, self._conversation, self._project_id)
        timeout = float(getattr(get_settings(), "chat_reference_media_timeout_seconds", 1.0))
        try:
            return future.result(timeout=timeout)
        except Exception:  # 等不到就照原本顯示最近那筆
            return _without_decision(tool_steps, self._conversation)

    def _candidate_key(self, tool_steps: list[dict[str, Any]]) -> tuple[str, ...]:
        candidates = [*self._earlier, *media_candidates(tool_steps)]
        return tuple(f"{c['image_id']}\x00{c['text'][:80]}" for c in candidates)


_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="reply-media")
