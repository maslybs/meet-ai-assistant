# Gemini LiveKit Voice & Video Agent

Доступ із Meet за кодом власника або власним ключем: [налаштування й керування кодами](docs/assistant-access.md). На чинному сервері доступ уже ввімкнено; керування: [assistant-access-live.md](docs/assistant-access-live.md).

У Meet 1.1.9 особиста пам’ять прив’язана до підписаного сервером профілю. Кожний виклик має окрему кімнату; код доступу й ключ ШІ не об’єднують пам’ять користувачів. Спарені пристрої мають спільну пам’ять профілю. Збереження, джерела, видалення й перевірки ізоляції: [керування пам’яттю](../meet-app/docs/user-memory-call-signals/server-guide.md).

This project deploys a LiveKit worker that runs a Gemini Realtime multi‑modal agent.  
It listens for room jobs, subscribes to the participant’s audio/video feeds, and replies in real time with speech synthesized responses.

Для особистого дзвінка Meet запрошує окремого агента в нову кімнату. Після завершення розмови кімната закривається, а особиста пам’ять лишається на сервері для наступного дзвінка підтвердженого профілю. Відео камери або показаного екрана надходить під час розмови.

---

## Prerequisites

1. **Environment variables**  
   Create a `.env` file and provide:
   - `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `VOICE_AGENT_ROOM`
   - `GEMINI_API_KEY` with access to Gemini Realtime
   - Optional overrides such as  `GEMINI_MODEL`, `GEMINI_TTS_VOICE`, `GEMINI_TEMPERATURE`, `VOICE_AGENT_NAME`
   - To let Gemini use Google Search, set `GEMINI_ENABLE_SEARCH=true` (or override per job metadata with `enable_search`)

2. **Python environment**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install --upgrade pip
   pip install -r requirements.txt
   python -m pip install "livekit-agents[images]"   # для відео-енкодингу
   ```

3. **Prompt management**  
   - Edit `prompt.md` to adjust Hanna’s base persona in Ukrainian.  
   - To override the prompt dynamically, set `VOICE_AGENT_PROMPT_FILE=/path/to/custom.md` or provide `VOICE_AGENT_INSTRUCTIONS` directly in env.

4. **Autostart (optional)**  
   If you want to run the worker without passing CLI arguments, add `VOICE_AGENT_ROOM=<room-name>` to your `.env`.  
   When set, `python main.py` behaves like `python main.py connect --room <room-name>` using the credentials from `.env`.

---

## Running the Worker

```bash
source .venv/bin/activate
python main.py
```

Працюй з кореня репозиторію, де розміщені `prompt.md` та `.env`. Якщо `.venv` ще не створено, виконай кроки з розділу «Python environment» перед запуском.

The worker:
- waits for LiveKit jobs, connects to the room, and wires audio/video to the Gemini Realtime model;
- refuses to become the first host unless `VOICE_AGENT_WAIT_FOR_OCCUPANT=false`.
- automatically terminates a few seconds after the last remote participant leaves (tune via `VOICE_AGENT_ROOM_EMPTY_SHUTDOWN_DELAY`, disable with `VOICE_AGENT_TERMINATE_ON_EMPTY=false`). Якщо `VOICE_AGENT_CLOSE_ROOM_ON_EMPTY=true` (за замовчуванням), кімната закривається через LiveKit API.

For development or production deployments using `start`, `dev`, or LiveKit Cloud agent dispatch, ensure the same environment variables are supplied.

---

## Video Behaviour

- **Immediate video consumption**: when a participant’s camera is active, the agent streams video to Gemini without additional prompts.
- **User controls**: the agent exposes tool calls `disable_video_feed` and `enable_video_feed`. A user instruction like “turn off video” pauses frame streaming; “turn video back on” resumes it.
- **Adaptive frame rate**: video sampling employs `VoiceActivityVideoSampler`. Tune the cadence via:
  - `VOICE_AGENT_VIDEO_FPS_SPEAKING` (default `1.0` fps)
  - `VOICE_AGENT_VIDEO_FPS_SILENT` (default `0.3` fps)
- **Personal greeting**: the first conversation has a short, truthful introduction and asks how to address the user. Later calls use the name learned from this verified user's own speech, with varying short greetings and no repeated introduction. Paired devices share the preference; other profiles and guest rooms do not. Resume after pause is not a new introduction. See `docs/personal-greeting/review.md` for checks and limits.

Because video encoding uses Pillow, failure to install `livekit-agents[images]` (or at least `Pillow>=10`) will trigger runtime errors.

---

## Continuous Availability

- `RoomInputOptions(close_on_disconnect=False)` keeps the media pipeline alive while participants are present.
- Custom participant event hooks reconnect RoomIO to the next arriving participant, restoring audio/video automatically.
- `user_away_timeout=None` disables idle timeouts inside `AgentSession`, so the agent won’t shut down mid-conversation.
- Automatic shutdown on an empty room prevents idle resource usage; set `VOICE_AGENT_TERMINATE_ON_EMPTY=false` (or metadata `terminate_on_empty: false`) if you prefer the previous “always on” behaviour. Для повного очищення контексту можна окремо вимкнути `VOICE_AGENT_CLOSE_ROOM_ON_EMPTY`.

---

## Additional Configuration

- `VOICE_AGENT_INSTRUCTIONS` – customise the system prompt (language, tone, persona).
- By default the assistant introduces herself as **Hanna**, a polite Ukrainian-speaking helper who offers practical guidance. She never mentions physical abilities unprompted but will answer health-related questions delicately if the user explicitly asks.
- `GEMINI_MODEL`, `GEMINI_TTS_VOICE`, `GEMINI_TEMPERATURE` – override model, voice, and creativity.
- `VOICE_AGENT_REALTIME_MODEL_OVERRIDE` — задає модель для всіх розмов, навіть якщо клієнт передає іншу. Порожнє значення повертає звичайний вибір моделі. `gemini-3.1-flash-live-preview` працює з середнім рівнем міркувань і послідовними викликами інструментів; голос задається окремо.
- `GEMINI_ENABLE_SEARCH` – enable the experimental Gemini Google Search tool. Supported overrides: job metadata can pass `enable_search: true` to toggle it per room/session.
- `browse_web_page` – тул для завантаження веб-сторінок. Повертає Markdown з посиланнями, що дозволяє користувачу переходити по них у наступних запитах.
  - **Jina Reader (основний метод)** – безкоштовний API (1000 запитів/день), обходить більшість блокувань. Налаштування:
    - `VOICE_AGENT_JINA_ENABLED` – увімкнути/вимкнути Jina (за замовчуванням `1`)
    - `JINA_API_KEY` – опційний ключ для збільшення лімітів
    - `VOICE_AGENT_JINA_TIMEOUT` – таймаут запиту (за замовчуванням 30 сек)
  - **Playwright (fallback)** – headless Chromium, використовується якщо Jina недоступна. Налаштування: `VOICE_AGENT_PLAYWRIGHT_FALLBACK`, `VOICE_AGENT_BROWSER_HOME`, `VOICE_AGENT_BROWSER_TIMEOUT_MS`, `VOICE_AGENT_BROWSER_MAX_CHARS`, `VOICE_AGENT_BROWSER_USER_AGENT`, `VOICE_AGENT_BROWSER_LOCALE`, `VOICE_AGENT_BROWSER_TIMEZONE`, `VOICE_AGENT_BROWSER_WAIT_UNTIL`, `VOICE_AGENT_BROWSER_CHROMIUM_ARGS`, `VOICE_AGENT_BROWSER_VIEWPORT_WIDTH`, `VOICE_AGENT_BROWSER_VIEWPORT_HEIGHT`, `VOICE_AGENT_BROWSER_EXTRA_WAIT_MS`, `VOICE_AGENT_BROWSER_IDLE_SECONDS`, `VOICE_AGENT_BROWSER_ENABLE_PROXY`.
- **Webshare auto-proxy (для Playwright fallback)** – якщо потрібно маскуватися під різні IP, задайте `VOICE_AGENT_WEBSHARE_API_KEY`, опційно `VOICE_AGENT_WEBSHARE_QUERY` та `VOICE_AGENT_WEBSHARE_TIMEOUT`. Для статичного проксі задайте `VOICE_AGENT_BROWSER_PROXY_SERVER/USERNAME/PASSWORD`. Щоб вимкнути проксі, поставте `VOICE_AGENT_BROWSER_ENABLE_PROXY=0`.
- `google_search_api` – тул, що використовує Google Programmable Search JSON API і повертає короткі результати пошуку (назва, лінк, сніпет). Налаштування: `GOOGLE_SEARCH_API_KEY`, `GOOGLE_SEARCH_ENGINE_ID` (cx), `GOOGLE_SEARCH_LANG`, `GOOGLE_SEARCH_SAFE`, `GOOGLE_SEARCH_SITE_RESTRICT`, `GOOGLE_SEARCH_DATE_RESTRICT`. Якщо ці змінні не задано, агент повідомить, що пошук недоступний.
- `current_time_utc_plus3` – тул для оголошення поточного часу у Києві/UTC+3. За потреби можна змінити часовий пояс `VOICE_AGENT_TIMEZONE` або задати зсув `VOICE_AGENT_TIME_OFFSET_HOURS`.
- `fetch_rss_news` – тул для читання RSS. Список доступних категорій та їх URL винесено у файл `voice_agent/data/rss_feeds.json` (можна замінити через `VOICE_AGENT_RSS_CATALOG_FILE`). Асистент перед викликом інструмента озвучує категорії з цього каталогу і підставляє відповідний URL або `id`. Аргумент `feed_url` обов'язковий: якщо його не передати, тул поверне інструкцію з переліком стрічок. Ліміт публікацій задається аргументом `limit` чи `VOICE_AGENT_RSS_LIMIT`; `VOICE_AGENT_RSS_USER_AGENT` визначає HTTP User-Agent.
- `VOICE_AGENT_RSS_CATALOG_FILE` – шлях до користувацького JSON з переліком RSS (формат такий самий, як у `voice_agent/data/rss_feeds.json`). Дозволяє додавати нові сайти без змін у коді.
- `list_radio_feeds`, `get_radio_episodes`, `search_radio_episodes`, `play_radio_episode`, `play_audio_url`, `stop_radio_playback`, `radio_playback_status` – туди додано radio/RSS playback. Каталог лежить у `voice_agent/data/radio_feeds.json` або задається через `VOICE_AGENT_RADIO_CATALOG_FILE`. Для `ukr-radio.bgdn.dev` скопіюй RSS URL каналу/програми з `https://ukr-radio.bgdn.dev/programs/` або власну стрічку з `/builder/` і встав у поле `url`. Програвання йде через окремий LiveKit audio track та `ffmpeg`; на сервері має бути встановлений `ffmpeg`, або задай шлях у `VOICE_AGENT_FFMPEG_BIN`.
- `VOICE_AGENT_TERMINATE_ON_EMPTY` – завершує воркер, коли в кімнаті нікого не лишилося (true за замовчуванням). `VOICE_AGENT_CLOSE_ROOM_ON_EMPTY` – одразу викликає `DeleteRoom` у LiveKit після виходу всіх. `VOICE_AGENT_ROOM_EMPTY_SHUTDOWN_DELAY` – затримка перед завершенням (секунди). `VOICE_AGENT_GREETING_DELAY` – затримка перед автоматичним привітанням (секунди, стандартно 0.5).
- `VOICE_AGENT_WAIT_FOR_OCCUPANT`, `VOICE_AGENT_POLL_SECONDS`, `VOICE_AGENT_WAIT_TIMEOUT` – control the pre-join guard that prevents the agent from being the first participant.
- `VOICE_AGENT_MIN_INTERRUPTION_DURATION`, `VOICE_AGENT_MIN_INTERRUPTION_WORDS`, `VOICE_AGENT_MIN_ENDPOINTING_DELAY` – тонке налаштування поведінки “barge-in”, коли користувач перебиває поточну відповідь. За замовчуванням агент реагує після ~0.2 секунди нового мовлення.

Refer to the official documentation for advanced deployment options:
- [LiveKit Agents](https://docs.livekit.io/agents/start/voice-ai/)
- [Live Video & Vision](https://docs.livekit.io/agents/build/vision/)
- [LiveKit Cloud/Dispatch setup](https://docs.livekit.io/cloud/overview/)

---

## Quick Checklist

1. Activate virtualenv → `source .venv/bin/activate`
2. Install dependencies → `pip install -r requirements.txt`
3. (For the browser tool) Install the renderer → `python -m playwright install chromium`
4. (Linux) Install the system packages required by headless Chromium (GTK, NSS, ALSA, libdrm, etc.). If anything is missing, `playwright install` will list the exact packages.
5. Populate `.env` with LiveKit/Gemini credentials, prompt overrides (if any), and optional video settings
6. Launch the worker → `python main.py`
7. Join the target room from the client; the agent should greet you immediately, consuming audio and video in real time

## Картки, знімки сайтів і вибіркова пам’ять

Помічниця Ганна говорить про себе в жіночому роді. Додаткові дані товару чи статті можна тихо показати на фоні розмови: зображення на весь екран, назва, опис і джерело. Голосове пояснення залишається самодостатнім; оголошувати показ не потрібно. `inspect_web_page` відкриває сторінку у Chromium та аналізує її знімок, меню й видимі елементи. Для знімків використовується ключ поточного користувача; модель задається через `VOICE_AGENT_VISION_MODEL` (за замовчуванням `gemini-3.1-flash-lite-preview`). Браузер обслуговує одну сторінку за раз, а знімок охоплює лише видиму область.

`list_live_radio_stations` і `play_live_radio` використовують готовий каталог прямих ефірів Хіт FM, Radio Relax, KISS FM і Radio ROKS з офіційних плеєрів. Каталог `data/live_radio.json` відокремлений від записаних передач RSS. `find_audio_source` перевіряє інші прямі потоки, сторінки радіостанцій і списки M3U/PLS; знайдений потік передається у `play_audio_url`. Прохання завершити зустріч викликає `end_meeting`: зупиняється аудіо, відтворюється коротке прощання голосом Leda, і помічник виходить із розмови.

Для видалення частини особистої пам’яті помічник спочатку викликає `search_personal_memory`, потім передає вибрані факти й точні фрагменти історії у `forget_memory_parts`. Інші факти й профілі залишаються без змін. Повне очищення потребує окремого прямого прохання. Видалення стосується постійної пам’яті; тимчасовий контекст поточної розмови зберігається до її завершення.

Коротка історія має межу 160 000 символів на профіль, контекст недавніх повідомлень — 12 000. Важливі факти зберігаються окремо й не видаляються через давність або старий ліміт у 200 записів. Повтори об’єднуються; пошук дістає й давні факти. Межа фактів — 1 000 000 символів на профіль: при її досягненні помічник повідомляє про незбережений новий факт замість тихого видалення попередніх.

Під час довгих викликів інструментів сервер надсилає стан роботи в `assistant-activity`. Застосунок після короткої затримки відтворює тихий місцевий сигнал; він припиняється під час мовлення, завершення дії, паузи або розриву зв’язку. Обмежений час дії сигналу захищає від нескінченного повторення після втрати повідомлення.
