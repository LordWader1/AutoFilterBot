<div align="center">

<!-- Header Banner (SVG with built-in CSS gradient & animation) -->
<img src="https://capsule-render.vercel.app/api?type=waving&color=0:0F172A,50:1E3A8A,100:26A5E4&height=210&section=header&text=AutoFilter%20Bot&fontSize=52&fontColor=ffffff&fontAlignY=38&desc=Search%20your%20Telegram%20channel.%20Find%20a%20match.%20Get%20the%20file.&descAlignY=62&descSize=16&animation=fadeIn" width="100%" alt="AutoFilter Bot Banner" />

<br/>

<!-- Tech Stack Badges -->
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![Telegram](https://img.shields.io/badge/Telegram-Bot%20API-26A5E4?style=for-the-badge&logo=telegram&logoColor=white)](https://telegram.org/)
[![MongoDB](https://img.shields.io/badge/MongoDB-Text%20Index-47A248?style=for-the-badge&logo=mongodb&logoColor=white)](https://www.mongodb.com/)
[![Heroku](https://img.shields.io/badge/Deploy-Heroku-430098?style=for-the-badge&logo=heroku&logoColor=white)](https://www.heroku.com/)

<!-- Dynamic GitHub Repo Stats Badges -->
[![GitHub Stars](https://img.shields.io/github/stars/LordWader1/AutoFilterBot?style=for-the-badge&logo=github&color=F59E0B)](https://github.com/LordWader1/AutoFilterBot/stargazers)
[![GitHub Forks](https://img.shields.io/github/forks/LordWader1/AutoFilterBot?style=for-the-badge&logo=github&color=3B82F6)](https://github.com/LordWader1/AutoFilterBot/network/members)
[![GitHub Issues](https://img.shields.io/github/issues/LordWader1/AutoFilterBot?style=for-the-badge&logo=github&color=EF4444)](https://github.com/LordWader1/AutoFilterBot/issues)
[![GitHub License](https://img.shields.io/github/license/LordWader1/AutoFilterBot?style=for-the-badge&color=10B981)](https://github.com/LordWader1/AutoFilterBot/blob/main/LICENSE)

<p>
  <strong>A scalable Telegram file discovery bot built for massive libraries (8.5L+ files) and high user concurrency.</strong><br/>
  Powered by MongoDB text indexing, in-memory LRU/singleflight caching, resilient multi-fallback delivery, and auto-cleaning search panels.
</p>

<a href="https://heroku.com/deploy?template=https://github.com/LordWader1/AutoFilterBot">
  <img src="https://www.herokucdn.com/deploy/button.svg" alt="Deploy to Heroku" height="40" />
</a>

<br/><br/>

<p>
  <a href="#-overview">Overview</a> •
  <a href="#-key-features">Features</a> •
  <a href="#-configuration">Configuration</a> •
  <a href="#%EF%B8%8F-deploy-to-heroku">Deploy</a> •
  <a href="#-bot-commands">Commands</a> •
  <a href="#-troubleshooting">Troubleshooting</a>
</p>

</div>

---

## ✨ Overview

**AutoFilter Bot** turns any Telegram channel into a fast, searchable file library. Users send a movie title, series name, document name, or keyword; the bot queries its MongoDB index, serves paginated results from memory, delivers the chosen file directly in private chat, and automatically removes expired search panels while keeping every delivered file intact.

### ⚡ Request Lifecycle

```mermaid
flowchart TD
    A["💬 User sends a keyword"] --> B["🛡️ Rate-Limit & Force-Sub Cache Check"]
    B --> C{"⚡ In-Memory LRU / Singleflight Cache"}
    C -->|Cache Hit| E["📄 Paginated Inline Results"]
    C -->|Cache Miss| D["🍃 MongoDB $text Search<br/>(newest first, guarded regex fallback)"]
    D --> E
    E --> F["👆 User taps a file"]
    F --> G["📦 Resilient Delivery Pipeline<br/>1. send_cached_media (file_id)<br/>2. Pyrogram copy_message<br/>3. Bot API copyMessage"]
    G --> H["🧹 Auto-Delete Search Panel after SEARCH_PANEL_TTL<br/>(Delivered files remain in chat)"]
```

---

## 🚀 Key Features

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🔍 High-Scale Search (Newest First)</h3>
      MongoDB <code>$text</code> search across <code>file_name</code> and <code>caption</code> (built in the background without blocking startup), ordered <b>newest files first</b> (<code>message_id: -1</code>) with a concurrency-limited reverse-scan regex fallback.
    </td>
    <td width="50%" valign="top">
      <h3>⚡ Caching & Singleflight</h3>
      Bounded LRU/TTL search cache and singleflight deduplication ensure concurrent identical queries share a single database lookup.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>📑 Zero-Latency Pagination</h3>
      <kbd>⬅️ Prev</kbd> and <kbd>Next ➡️</kbd> buttons read directly from the in-memory session cache with zero repeated database scans.
    </td>
    <td width="50%" valign="top">
      <h3>📦 Resilient File Delivery</h3>
      Tries <code>send_cached_media</code> via <code>file_id</code> first, then falls back to Pyrogram <code>copy_message</code> and Bot API <code>copyMessage</code>—surviving Heroku dyno restarts and <code>.session</code> wipes.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>🧹 Auto-Clean Search Panels</h3>
      Automatically deletes search result panels and expires sessions after <code>SEARCH_PANEL_TTL</code> (default <code>5 min</code>, refreshed on pagination) while preserving delivered files.
    </td>
    <td width="50%" valign="top">
      <h3>🛡️ Flood & Load Protection</h3>
      Per-user cooldowns, MongoDB query timeouts (<code>max_time_ms</code>), <code>FloodWait</code> retries, and bounded concurrency semaphores keep the bot responsive under load.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>📢 Cached Force-Subscribe</h3>
      Runtime-managed force-subscribe channels with cached channel and membership checks—no redeploy required.
    </td>
    <td width="50%" valign="top">
      <h3>🛠️ Auto-Indexing & Admin Suite</h3>
      Live indexing of new uploads, inline admin control panel, O(1) estimated stats, <code>/clearcache</code>, guarded <code>/reindex</code>, and batched <code>/broadcast</code>.
    </td>
  </tr>
  <tr>
    <td colspan="2" valign="top">
      <h3>🔗 Admin-Only Shareable File Links</h3>
      Admins can forward/send any file directly to the bot or use <code>/link</code> (reply or message ID) to generate a random deep link (<code>?start=file_&lt;token&gt;</code>) accessible to anyone—without exposing all database files—and revoke it anytime via <code>/dellink</code> or the inline <b>Revoke Link</b> button.
    </td>
  </tr>
</table>

---

## 🧭 User Experience & Supported Media

<table>
  <tr>
    <td width="58%" valign="top">
      <h4>How Users Interact</h4>
      <ol>
        <li>Open the bot and send <kbd>/start</kbd> (or open an admin share link <code>?start=file_&lt;token&gt;</code>).</li>
        <li>Send any keyword with letters or numbers (e.g., <code>Avengers Endgame</code>); newest uploads appear first.</li>
        <li>Browse results using <kbd>⬅️ Prev</kbd> / <kbd>Next ➡️</kbd>.</li>
        <li>Tap a file to receive it immediately in private chat.</li>
        <li>After <code>SEARCH_PANEL_TTL</code> (default 5 min), the search panel auto-cleans while received files stay.</li>
      </ol>
    </td>
    <td width="42%" valign="top">
      <h4>Supported Media Types</h4>
      Indexed by <code>auto_indexer</code> and <code>save_file</code>:
      <ul>
        <li>📄 Documents & Archives (<code>document</code>)</li>
        <li>🎬 Videos (<code>video</code>)</li>
        <li>🎵 Audio Files (<code>audio</code>)</li>
        <li>🎞️ Animations / GIFs (<code>animation</code>)</li>
        <li>🖼️ Photos (<code>photo</code>)</li>
      </ul>
      <sub>Delivery depends on valid <code>file_id</code>s or channel message availability.</sub>
    </td>
  </tr>
</table>

---

## ⚙️ Requirements

- **Python 3.11+** (`runtime.txt` targets `python-3.11.6`)
- **Telegram Bot Token** from [@BotFather](https://t.me/BotFather)
- **Telegram API ID & Hash** from [my.telegram.org](https://my.telegram.org)
- **MongoDB Database** (e.g., [MongoDB Atlas](https://www.mongodb.com/atlas))
- **Source Telegram Channel** where the bot is an administrator
- **Heroku Account** (if deploying to Heroku)

---

## 🔐 Configuration

Create a local `.env` file or configure these as **Heroku Config Vars**.

| Variable | Status | Default | Description |
|---|:---:|:---:|---|
| `API_ID` | `Required` | — | Telegram API application ID |
| `API_HASH` | `Required` | — | Telegram API application hash |
| `BOT_TOKEN` | `Required` | — | Bot token from BotFather |
| `ADMIN_ID` | `Required` | — | Numeric Telegram user ID of the bot administrator |
| `DATABASE_URL` | `Required` | — | MongoDB connection URI |
| `CHANNEL_ID` | `Required` | — | Source channel ID (typically starts with `-100`) |
| `SESSION_STRING` | `Optional` | — | Pyrogram user session string (only needed for `/index` and `/reindex` on historical posts) |
| `BOT_NAME` | `Optional` | `Auto Filter Bot` | Display name of the bot |
| `RESULTS_PER_PAGE` | `Optional` | `10` | Results shown per page (clamped `1`–`10`) |
| `MAX_SEARCH_RESULTS` | `Optional` | `200` | Max results fetched/cached per search (clamped `20`–`500`) |
| `SEARCH_TIMEOUT_MS` | `Optional` | `5000` | MongoDB query timeout in ms (clamped `1000`–`30000`) |
| `SEARCH_PANEL_TTL` | `Optional` | `300` | Seconds before auto-deleting search panels/sessions (`0` disables) |
| `WORKERS` | `Optional` | `16` | Pyrogram worker count (clamped `4`–`32`) |
| `LOG_LEVEL` | `Optional` | `INFO` | Logging verbosity level |

> [!TIP]
> **No `SESSION_STRING` is required for normal operation.** The bot runs entirely on `BOT_TOKEN`—just add it as an administrator in your source channel so it can index new posts and copy messages.

<details>
<summary><strong>📄 Click to view example <code>.env</code> template</strong></summary>

```env
API_ID=123456
API_HASH=your_api_hash
BOT_TOKEN=123456:your_bot_token
ADMIN_ID=123456789
DATABASE_URL=mongodb+srv://username:password@cluster.example.mongodb.net/?retryWrites=true&w=majority
CHANNEL_ID=-1001234567890
BOT_NAME=Auto Filter Bot
RESULTS_PER_PAGE=10
MAX_SEARCH_RESULTS=200
SEARCH_TIMEOUT_MS=5000
SEARCH_PANEL_TTL=300
WORKERS=16
LOG_LEVEL=INFO
```

</details>

> [!CAUTION]
> Never commit `.env`, `.session` files, credentials, or database passwords to Git.

---

## ☁️ Deploy to Heroku

This repository runs as a continuous `worker` dyno (`Procfile`: `worker: python bot.py`).

### Option A: One-Click Deploy to Heroku
Click the button below to deploy directly (if your fork includes an `app.json` manifest; otherwise use **Option B** via Heroku CLI), then enable the `worker` dyno under **Resources**:

<p align="left">
  <a href="https://heroku.com/deploy?template=https://github.com/LordWader1/AutoFilterBot">
    <img src="https://www.herokucdn.com/deploy/button.svg" alt="Deploy to Heroku" />
  </a>
</p>

### Option B: Deploy via Heroku CLI

#### 1. Create the Heroku App
```bash
heroku login
heroku create YOUR-APP-NAME
```

#### 2. Add Config Vars
Navigate to **Heroku Dashboard → Your App → Settings → Config Vars** and add all required variables (`API_ID`, `API_HASH`, `BOT_TOKEN`, `ADMIN_ID`, `DATABASE_URL`, `CHANNEL_ID`) plus any optional tuning variables like `SEARCH_PANEL_TTL`.

#### 3. Push & Deploy
```bash
heroku git:remote -a YOUR-APP-NAME
git add .
git commit -m "Update AutoFilter Bot"
git push heroku main
```
<sub>Using <code>master</code> instead? Run <code>git push heroku master</code>.</sub>

#### 4. Enable Worker & Tail Logs
```bash
heroku ps:scale worker=1 -a YOUR-APP-NAME
heroku logs --tail -a YOUR-APP-NAME
```
<sub>Run only <strong>one</strong> worker instance per bot token.</sub>

---

## 🛡️ Channel Setup, Indexing & Force Subscribe

### Source Channel Setup
1. Open your source Telegram channel and add the bot as an **Administrator** (with permissions to read/post messages).
2. Set `CHANNEL_ID` in your environment variables.
3. Post a test file while the bot is running and search for it in private chat.

> [!NOTE]
> **Existing vs. New Files & Large Databases (8.5L+ files):**
> - **New uploads** are auto-indexed in MongoDB while the bot is running.
> - **Older channel history** cannot be scanned in bot-only mode due to Telegram Bot API limits. Either import your existing MongoDB collection (`autofilter_bot.files`) or provide `SESSION_STRING` to run `/index`.
> - **Zero-downtime indexing:** On startup, the bot checks for `file_name_caption_text`. If missing or using a legacy `caption`-only index, it builds the updated index in the background without blocking startup and serves queries via the guarded regex fallback until ready.

### 📢 Force Subscribe
Users must join configured channel(s) before searching, paging, or opening shared file links (admins bypass this check). Manage channels live without redeploying:
1. Add the bot as an **Admin** in the target channel (enable *Invite Users via Link* for private channels).
2. Send <kbd>/panel</kbd> → **📢 Force Subscribe** → **➕ Add channel**, or run `/addfsub @channelname`.
3. Tap **🔍 Check access** to verify permissions.
<sub>When a user joins after opening a share link and taps <b>✅ I've Joined</b>, the bot verifies membership and sends the shared file automatically.</sub>

---

## 🤖 Bot Commands

### 👤 User Commands
| Command / Action | Description |
|---|---|
| `/start` | Start the bot and display welcome instructions |
| `/help` | Show usage help |
| *Send any keyword* | Search indexed files |
| *Tap a result* | Deliver the selected file to private chat |
| <kbd>⬅️ Prev</kbd> / <kbd>Next ➡️</kbd> | Browse pages (refreshes the panel auto-delete timer) |

### 👑 Admin Commands <sub>(Restricted to <code>ADMIN_ID</code>)</sub>
| Command | Description |
|---|---|
| `/panel` or `/admin` | Open the interactive admin control panel |
| `/fsub` | List configured force-subscribe channels |
| `/addfsub <@username \| -100ID>` | Add a force-subscribe channel |
| `/delfsub <@username \| -100ID>` | Remove a force-subscribe channel |
| `/cancel` | Cancel a pending channel-add prompt |
| `/stats` | Show O(1) estimated user/file counts and active search engine mode |
| `/users` | Show estimated registered user count |
| `/clearcache` | Flush in-memory search caches and stored query sessions |
| `/link` *(or `/genlink`)* | Generate a shareable deep link (forward/send a file directly, reply to media, or pass `<message_id>` / `t.me` post link) |
| `/dellink <token_or_url>` | Revoke an active shareable file link |
| `/index` | Index historical channel posts (requires `SESSION_STRING`) |
| `/reindex confirm` | Drop and re-index channel history (requires `SESSION_STRING` + `confirm`) |
| `/broadcast` *(reply to message)* | Broadcast the replied message to registered users in batches |

---

## 🧰 Project Structure

<details>
<summary><strong>📁 Click to expand repository tree</strong></summary>

```text
AutoFilterBot-main/
├── bot.py              # Entry point & client lifecycle
├── config.py           # Environment parsing & clamped defaults
├── database.py         # MongoDB client, indexing, share links & O(1) stats
├── delivery.py         # 3-layer resilient file delivery pipeline
├── fsub.py             # Force-subscribe cache & membership checks
├── indexer.py          # Auto-indexer & historical indexing logic
├── search.py           # LRU/singleflight cache, $text & regex fallback
├── handlers/
│   ├── admin.py        # Admin commands, share-link generator & broadcast
│   ├── callbacks.py    # Pagination, file delivery & panel callbacks
│   ├── panel.py        # Interactive inline admin panel & link revocation
│   ├── search.py       # Keyword search & auto-clean TTL scheduler
│   └── start.py        # /start, share-link delivery & /help handlers
├── requirements.txt
├── Procfile
├── runtime.txt
├── Dockerfile
├── .gitignore
├── CHANGELOG
├── LICENSE
└── README.md
```

</details>

---

## 🩺 Troubleshooting

| Issue | Resolution |
|---|---|
| **Bot does not start** | Verify `API_ID`, `API_HASH`, `BOT_TOKEN`, `DATABASE_URL`, and inspect `heroku logs --tail`. |
| **MongoDB connection fails** | Check `DATABASE_URL`, Atlas IP/Network Access allowlist, and database user permissions. |
| **Slow search right after deploy** | Check logs for `"Building background text index..."`. Once `"Background text index 'file_name_caption_text' is ready."` appears (and Atlas has sufficient disk quota), `$text` indexing takes over. |
| **Search panel disappears** | Expected behavior when `SEARCH_PANEL_TTL` is active (default `300`s); delivered files remain in chat. Increase the value or set `0` to disable. |
| **File cannot be delivered** | Inspect `heroku logs --tail`; confirm the bot is an admin in the source channel and `file_id` or `channel_id` + `message_id` is valid. |
| **`/index` or `/reindex` skips old posts** | Historical scanning requires `SESSION_STRING`. In bot-only mode, only new uploads are auto-indexed. |

---

## 🔒 Security & Responsible Use

- Keep bot tokens, API credentials, `SESSION_STRING`, and MongoDB URIs strictly private.
- Restrict administrative controls to your own Telegram user ID (`ADMIN_ID`).
- Only index and distribute files you are authorized to share.

<div align="center">

<br/>

<sub><strong>AutoFilter Bot</strong> · Engineered with Python, Pyrogram, and MongoDB</sub>

<img src="https://capsule-render.vercel.app/api?type=waving&color=0:26A5E4,50:1E3A8A,100:0F172A&height=100&section=footer" width="100%" alt="Footer Wave" />

</div>
