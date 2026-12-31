# 內網語音 API

給公司內部程式用的語音轉文字與文字轉語音。格式照 OpenAI 的語音 API，用 OpenAI 的 SDK 只要換網址與標頭。

- 網址：`https://<站台網址>/api/speech/v1`
- 公司內網用自架的模型不用金鑰。從外網呼叫，或要用會把內容送到公司外部的模型（Edge、Gemini、OpenAI），要帶自己的[帳號 API key](account-api-keys.md)。
- 標頭 `X-Client` 選填，值是你的程式名稱，例如 `meeting-worker`（英數字與 `.`、`_`、`-`，最多 64 字）。隨手測試可以省略；長期跑的程式請帶，公司網路出來的 IP 多半相同，沒有名字查不出是哪一支。它不是身分驗證。
- 請不要再直接連 GPU 主機：直連的流量沒有上限，會拖慢正式站的對話。

## 有哪些模型和聲音

```sh
curl https://<站台網址>/api/speech/v1/models
curl "https://<站台網址>/api/speech/v1/voices?model=cosyvoice"
```

- `models`：`id` 就是打 API 時 `model` 要填的值，`endpoint` 是用在合成還是辨識，`available` 為 `false` 代表你現在的身分不能用，`external` 為 `true` 代表內容會送到公司外部、要自己的金鑰。
- `voices`：`id` 就是 `voice` 要填的值，`default` 為 `true` 的是沒指定時用的聲音。省略 `model` 會全部列出。

| 模型 | 用途 | 語言 | 內網免金鑰 |
|---|---|---|---|
| `indextts` | 合成 | 國語、英文 | 可以 |
| `indextts-nurse` | 合成 | 國語、英文 | 可以 |
| `cosyvoice`、`voxcpm` | 合成 | 台語（直接寫一般中文） | 可以 |
| `breeze` | 辨識 | 國語、台語、英文 | 可以 |
| `edge-tts`、`gemini-tts` | 合成 | 多語 | 要自己的金鑰 |
| `gemini-live-batch`、`openai` | 辨識 | 多語 | 要自己的金鑰 |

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
| `model` | 預設 `breeze`（自架）。`gemini-live-batch`、`openai` 會把錄音送到公司外部，要用自己的金鑰，而且帳號要有權限 |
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
| `model` | 預設 `indextts`；其他見上面的表。音檔格式看 `models` 的 `response_format` |
| `voice` | 聲音 ID，見 `voices`；省略時用該引擎的預設聲音 |
| `table` | 只給 `cosyvoice`、`voxcpm`：用哪一版詞表把華語換成台語用詞。省略時用該模型的預設（`models` 的 `default_table`）。`none` 代表 `input` 已經是台語用字，照念不換，數字也不改 |

- 沒有的詞表版本回 400，錯誤訊息會列出目前有哪些版本。
- 部署改在後端查詞表、也放了 `v7` 的檔案時，多一版 `v7`：實驗用，不可給病人聽，只能從內網不帶金鑰測試。
- 只跑你指定的引擎，失敗就回 502，不會換別家；自架模型的文字不會送到公司外部。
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
| 400 | `model`、`response_format` 不支援，或 `X-Client` 有不能用的字 |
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
