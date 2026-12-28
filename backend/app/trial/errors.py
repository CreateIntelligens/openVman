"""Trial errors: a stable code plus a Chinese sentence the page can show as is."""

from __future__ import annotations

from fastapi import HTTPException

CREATE_PATH = "/api/v1/trials"
CONTACT_PATH = "/api/v1/trials/contact"
STATUS_PATH = "/api/v1/trial"
DOCUMENT_PATH = "/api/v1/trial/document"
SPEECH_PATH = "/api/v1/trial/speech"

# code → (HTTP 狀態, 可直接顯示的中文)。對外契約：代碼只加不改。
_ERRORS: dict[str, tuple[int, str]] = {
    "INVALID_INPUT": (400, "資料不完整或格式不正確，請檢查後再送出。"),
    "MESSAGE_TOO_LONG": (400, "訊息太長，請縮短後再送出。"),
    "SERVICE_UNAUTHORIZED": (401, "服務驗證失敗。"),
    "INVALID_KEY": (401, "試用連線已失效，請重新填寫資料。"),
    "ORIGIN_NOT_ALLOWED": (403, "這個網站不能使用試用服務。"),
    "NOT_A_TRIAL": (403, "這把金鑰不是試用金鑰。"),
    "CONTACT_ALREADY_USED": (409, "這個 Email 或電話已經試用過了。"),
    "ALREADY_UPLOADED": (409, "已經上傳過文件，每位訪客只能上傳一次。"),
    "UPLOAD_IN_PROGRESS": (409, "上一份文件還在處理，請稍候。"),
    "UPLOAD_ATTEMPTS_EXCEEDED": (409, "上傳失敗次數已達上限，請與我們聯絡。"),
    "TRIAL_EXPIRED": (410, "試用時間已經結束。"),
    "FILE_TOO_LARGE": (413, "檔案太大，請上傳較小的檔案。"),
    "SPEECH_TOO_LONG": (413, "這段錄音太長，請分段說。"),
    "UNSUPPORTED_FILE": (415, "只接受 .doc、.docx 與 .md 檔案。"),
    "UNSUPPORTED_AUDIO": (415, "無法讀取這段錄音，請重新錄音或改用打字。"),
    "NO_TEXT": (422, "讀不到文字，請確認檔案不是空白、加密或只有圖片。"),
    "NO_SPEECH": (422, "沒有聽清楚，請再說一次。"),
    "RATE_LIMITED": (429, "操作太頻繁，請稍後再試。"),
    "SPEECH_LIMIT_REACHED": (429, "今天的語音次數已經用完，請改用打字。"),
    "PROCESSING_FAILED": (503, "文件處理失敗，請再上傳一次。"),
    "SPEECH_UNAVAILABLE": (503, "語音辨識暫時無法使用，請稍後再試或改用打字。"),
    "TRIAL_UNAVAILABLE": (503, "暫時無法建立試用，請稍後再試。"),
    "TRIAL_CLOSED": (503, "試用目前沒有開放，請稍後再來。"),
}


class TrialError(HTTPException):
    def __init__(
        self, code: str, detail: str | None = None, *, retry_after: int | None = None,
    ) -> None:
        status_code, message = _ERRORS[code]
        self.code = code
        super().__init__(
            status_code=status_code,
            detail=detail or message,
            headers=(
                {"Retry-After": str(max(1, retry_after))} if retry_after is not None else None
            ),
        )

    def body(self) -> dict[str, str]:
        return {"code": self.code, "detail": str(self.detail)}


def error_message(code: str) -> str:
    return _ERRORS[code][1]


def is_trial_path(path: str) -> bool:
    return path in {CREATE_PATH, CONTACT_PATH, STATUS_PATH, DOCUMENT_PATH, SPEECH_PATH}
