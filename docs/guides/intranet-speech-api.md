# 內網語音 API

給公司內部程式用的語音轉文字與文字轉語音。格式照 OpenAI 的語音 API，用 OpenAI 的 SDK 只要換網址與標頭。

- 網址：`https://<站台網址>/api/speech/v1`
- 公司內網不用金鑰；從外網或雲端服務呼叫，要帶自己的[帳號 API key](account-api-keys.md)。
- 每個請求都要帶標頭 `X-Client`，值是你的程式名稱，例如 `meeting-worker`（英數字與 `.`、`_`、`-`，最多 64 字）。沒帶會回 400。它只用來統計誰在用，不是身分驗證。
- 請不要再直接連 GPU 主機：直連的流量沒有上限，會拖慢正式站的對話。

## 語音轉文字

```sh
curl https://<站台網址>/api/speech/v1/audio/transcriptions \
  -H "X-Client: meeting-worker" \
  -F file=@clip.wav \
  -F prompt="沉水泵、污泥泵" \
  -F response_format=verbose_json
```

| 欄位 | 說明 |
|---|---|
| `file` | 必填。一段錄音，最大 25 MB、5 分鐘。長錄音請先切成一句一句 |
| `model` | 預設 `breeze`（自架）。`gemini-live-batch` 會把錄音送到 Google，要明確指定，而且帳號要有權限 |
| `prompt` | 這次請求的詞彙表，用頓號或逗號分隔。Breeze 只吃前 223 個 token |
| `response_format` | `json`（預設）只回 `text`；`verbose_json` 另回引擎的判斷 |

`verbose_json` 的回應：

```json
{
  "text": "今天先討論沉水泵的交期",
  "model": "breeze",
  "duration": 3.2,
  "suspect": false,
  "reasons": [],
  "avg_logprob": -0.21,
  "compression_ratio": 1.0
}
```

- `suspect` 為 `true` 代表引擎認為這段不可信（雜音、重複、亂碼），文字照樣回給你，要不要用由你決定。原因在 `reasons`。
- 沒有時間點，所以沒有 OpenAI 的 `segments`、`words`，也不支援 `srt`、`vtt`。
- `language`、`temperature` 等其他 OpenAI 欄位會被忽略。台語會轉寫成華語文字。
- 只跑你指定的引擎，失敗就回 502，不會換別家。

## 文字轉語音

```sh
curl https://<站台網址>/api/speech/v1/audio/speech \
  -H "X-Client: meeting-worker" -H "Content-Type: application/json" \
  -d '{"model": "indextts", "input": "會議五分鐘後開始"}' -o speech.wav
```

| 欄位 | 說明 |
|---|---|
| `input` | 必填，最多 4096 字 |
| `model` | `indextts`（預設，國語與英文，出 wav）、`cosyvoice`（台語，出 mp3）、`voxcpm`（台語，出 mp3） |
| `voice` | 聲音 ID，省略時用該引擎的預設聲音 |

- 全部是自架引擎。文字不會送到 Edge 或 Gemini，引擎失敗就回 502。
- 不轉檔：`response_format` 只能省略，或填該引擎原生的格式。`speed` 只接受 1。

## 用 OpenAI 的 Python SDK

SDK 一定要填 `api_key`，內網請填 `intranet`。

```python
from openai import OpenAI

client = OpenAI(
    base_url="https://<站台網址>/api/speech/v1",
    api_key="intranet",
    default_headers={"X-Client": "meeting-worker"},
    max_retries=5,
)

with open("clip.wav", "rb") as audio:
    result = client.audio.transcriptions.create(
        model="breeze", file=audio, prompt="沉水泵、污泥泵",
        response_format="verbose_json",
    )
print(result.text, result.suspect, result.avg_logprob)

speech = client.audio.speech.create(model="indextts", voice="", input="會議五分鐘後開始")
speech.write_to_file("speech.wav")
```

## 上限與錯誤

所有呼叫端加起來同時只處理幾個請求，其餘照先後排隊。有人正在跟虛擬人對話時，會先等對話那一輪處理完，所以速度會忽快忽慢。你可以同時送 8 個，不必自己限速；等超過 60 秒或排隊的人太多會回 429，照 `Retry-After` 的秒數重試。用戶端的逾時請設 200 秒以上。

| 狀態碼 | 原因 |
|---|---|
| 400 | 沒帶 `X-Client`，或 `model`、`response_format` 不支援 |
| 401 | 從外網呼叫沒帶金鑰，或金鑰錯誤 |
| 403 | 帳號不能用這個引擎或聲音 |
| 413／415 | 音檔太大或太長／讀不出音訊 |
| 422 | 缺必填欄位，或欄位超出範圍 |
| 429 | 排隊太久，稍後重試 |
| 502 | 引擎失敗，可以重試 |
| 503 | 引擎沒有設定，或服務暫時無法使用 |

## 內容不會留下來

錄音的暫存檔用完即刪，合成的音檔不進快取。紀錄只有程式名稱、端點、引擎、秒數或字數、耗時與結果，沒有錄音、文字與詞彙表。Breeze 引擎本身也不留錄音與文字（2026-12-29 查過程式）。

例外是 `voxcpm`：引擎自己的執行紀錄會寫出要念的文字，機密內容請不要用它。
