# 591 租屋通知 Telegram 機器人

Telegram 機器人，定期查詢 591.com.tw 新北市／台北市新刊登的租屋物件，主動推播給訂閱使用者。

## 篩選條件

### 新北市
- **地區**：板橋、土城、中和、永和、新店、新莊、三重、鶯歌、三峽、樹林
- 獨立套房 ＋ 電梯大樓，租金 **22,000 以下**
- 整層住家 ＋ 電梯大樓／公寓，租金 **36,000 以下**

### 台北市（全區）
- 獨立套房 ＋ 電梯大樓，租金 **24,000 以下**
- 整層住家 ＋ 電梯大樓／公寓，租金 **39,000 以下**

### 共同條件
- **排除**：頂樓加蓋、仲介／代理人

## Telegram 指令

| 指令 | 說明 |
|---|---|
| `/start` | 開始使用並自動訂閱 |
| `/list` | 立即查詢台北市／新北市各最新 10 筆 |
| `/subscribe` | 訂閱通知 |
| `/unsubscribe` | 取消訂閱 |
| `/help` | 顯示說明 |

- 只有訂閱者會收到推播；使用者封鎖 bot 時會自動移除訂閱。
- 第一次啟動，或修改搜尋條件（`SEARCH_CONFIGS`）後重新部署時，只會記錄目前已有的物件、不推播，之後才推播新上架的物件。
- 也可以把 bot 加進群組，在群組內輸入 `/subscribe`，整個群組都會收到通知。

## 環境變數

| 變數 | 說明 | 必填 |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | 向 @BotFather 建立 bot 後取得 | ✅ |
| `CHECK_INTERVAL_MINUTES` | 檢查間隔，預設 5 分鐘 | 選填 |
| `BOT_DB_PATH` | SQLite 路徑，預設 `/data/bot_state.db` | 選填 |

## 建立 Telegram Bot

1. 在 Telegram 搜尋 **@BotFather**，傳送 `/newbot`
2. 依指示輸入 bot 顯示名稱與 username（需以 `bot` 結尾）
3. 取得 token（格式如 `123456789:AA...`），設為 `TELEGRAM_BOT_TOKEN`

bot 使用 long polling 主動向 Telegram 拉訊息，**不需要 webhook、公開網址或 ngrok**。

## 本機開發

```bash
# 建立虛擬環境並安裝依賴
python -m venv .venv
.venv/Scripts/activate        # Windows（macOS/Linux：source .venv/bin/activate）
pip install -r requirements.txt

# 設定環境變數（PowerShell：$env:TELEGRAM_BOT_TOKEN="xxx"）
export TELEGRAM_BOT_TOKEN=xxx
export BOT_DB_PATH=./bot_state.db

# 啟動
python telegram_bot.py
```

> 同一個 token 同時間只能有一個程式在 polling。本機測試時若 Fly.io 上也在跑，會出現 `Conflict` 錯誤，請先停掉其中一個，或另建一個測試用 bot。

## 測試爬蟲（不需 Telegram 帳號）

```bash
python -c "
import scraper_591
s = scraper_591._init_session()
listings = scraper_591.fetch_listings(s)
print(f'取得 {len(listings)} 筆')
for l in listings[:3]:
    print(f'  {l[\"section_name\"]} {l[\"title\"]} NT\${l[\"price\"]}')
    print(f'  {l[\"detail_url\"]}')
"
```

## 部署到 Fly.io

```bash
# 1. 安裝 Fly CLI
curl -L https://fly.io/install.sh | sh

# 2. 登入
fly auth login

# 3. 建立 app（若沿用既有的 rent591-line-bot 可略過 3、4）
fly apps create rent591-line-bot

# 4. 建立持久磁碟（SQLite 用）
fly volumes create bot_data --region nrt --size 1

# 5. 設定密鑰（從 LINE 版轉換時，可一併移除舊密鑰）
fly secrets set TELEGRAM_BOT_TOKEN=xxx
fly secrets unset LINE_CHANNEL_ACCESS_TOKEN LINE_CHANNEL_SECRET

# 6. 部署
fly deploy
```

## 架構

```
telegram_bot.py   — python-telegram-bot（long polling）+ JobQueue 排程 + SQLite
scraper_591.py    — 591.com.tw HTTP API 客戶端
Dockerfile        — 容器化部署
fly.toml          — Fly.io 設定
```

## Fly.io 帳號申請步驟

1. 前往 https://fly.io/ 點擊 Sign Up
2. 可用 GitHub 帳號登入
3. 免費方案包含：3 個 shared-cpu VM + 3GB 持久磁碟
4. 不需信用卡即可開始（部分功能可能需要）
