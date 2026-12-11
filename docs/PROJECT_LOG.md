# Project log: Personal Voice Assistant ("Jarvis")

Chronological record of requests, decisions, observations, problems, fixes and outcomes.
Newest entries at the bottom. The short handover is [CLAUDE.md](../CLAUDE.md).

---

## 2026-09-27: Plan review and first build

**Request:** review the owner's plan (`personal-voice-assistant-plan.md`: Kaggle + Gradio share
link + Whisper + Qwen3-8B + Kokoro + plain SQLite memory), find weak points, build the best
version. Priorities: security ("not hackable") and speed; the owner wanted "data kept inside
the LLM model".

**Weak points found** (full table in [PLAN.md](PLAN.md)):
- A public Gradio share link with brute-forceable basic auth.
- Plain-text memory in a Kaggle dataset, and old versions kept forever, so "forget" didn't forget.
- Transcripts could end up in notebook logs.
- No 2FA.
- A 5 GB model download on every start.
- No streaming.
- Whisper `small` weak on Hinglish.
- One GPU used out of two.
- No idle shutdown.

**Key explanation given:** training personal data *into model weights* is not more secure. A
model file can be made to repeat its training data, and a fact can't be removed from it.
Encrypted, deletable memory is safer and more accurate. Fine-tuning is for style only.

**Owner decisions:**
- Kaggle only.
- **No Tailscale:** no apps on devices.
- **No passphrase:** the key lives in Kaggle Secrets.
- Tap mic, auto-stop on silence.
- 10-minute idle close.

**Built (Phases 0–4):**
- ngrok fixed domain + Google OAuth email allowlist, with a password page as fallback.
- FastAPI + custom HTML page instead of Gradio, because Gradio's mic can't auto-stop on silence.
- faster-whisper `large-v3-turbo` on GPU1; Ollama on GPU0.
- Streaming LLM output split into sentences, then Kokoro TTS.
- AES-256-GCM memory in RAM (SQLite `serialize`), `secure_delete`.
- Model cache notebook.
- Budget/usage meters.

**Model choice:** `qwen3.5:9b` (newer than `qwen3:8b`, which is the fallback), checked on the
Ollama library at build time.

## Free-of-cost and free-limit guard

**Request:** everything must be free.

**Found:** status polling every 5 s would exceed ngrok's 20,000 requests/month.

**Fixes:**
- MP3 instead of WAV (about 6× smaller).
- Status polling every 60 s, only while visible and online.
- A usage meter on the page.

**Request:** split Kaggle's 30 GPU hours per week evenly over 7 days (≈ 257 min/day), warn at
90 % and stop at 99 %.

**Built (`budget.py`):** four meters (GPU today, GPU over a rolling 7 days, ngrok requests, ngrok
data), plus:
- a spoken warning once, and a page banner;
- auto-stop at 99 %;
- a start-up refusal if a meter is at 99 % or fewer than 5 minutes are left, checked **before**
  the GPU setup;
- a 2-minute overhead counted per session.

## Phase 5: style fine-tuning

- 👍/👎 on replies.
- `finetune.ipynb`: Unsloth QLoRA on **Qwen3-8B**. A tuned Qwen3.5 can't load in Ollama,
  because of its separate vision mmproj.
- Budget-aware training with a stop callback.
- The GGUF is encrypted in chunks with `MEMORY_KEY`.
- The assistant runs a blind A/B test of the base and tuned models, then keeps the winner after
  30 ratings each.
- Only 👍 turns are used, and private-looking turns (numbers, emails, "password", "OTP") are excluded.

## First Kaggle runs: problems and fixes (in order)

| # | Symptom | Cause | Fix |
|---|---|---|---|
| 1 | No `kaggle.json` | Kaggle's new API tokens are one string | Support `KAGGLE_API_TOKEN` (`config.kaggle_credentials`) |
| 2 | Cache notebook failed instantly | Ollama installer needs `zstd` | `apt-get install zstd` first; internet check cell |
| 3 | `403 Forbidden` on first run | Kaggle answers 403 for a missing private dataset | Confirm via `datasets list --mine`; bad token still reported |
| 4 | `cryptography` conflicts | `pip -U cryptography` broke Kaggle's pins | Only `-U kaggle`; don't upgrade cryptography |
| 5 | Ollama 500 on first chat | Libraries symlinked from read-only input | Copy `lib/ollama` to local disk |
| 6 | `llama-server: permission denied`, CPU only | Notebook output loses the exec bit | `chmod -R a+rx /usr/local/lib/ollama`; reinstall fallback |
| 7 | Read timeout (120 s) | First model load reads ~6 GB | Separate `load_model` with a 10-min timeout; log device/speed |
| 8 | Failed starts not counted | Crash before the first save | `main.run` records usage on crash |

**Measurements after the fixes** (Kaggle T4 x2):

| What | Result |
|---|---|
| Ready time | 358 s, then 222 s (parallel loading), then **148 s** (skip `cuda_v13` copy) |
| Setup steps | packages 19 s, ngrok 1 s, Ollama install 33 s, start 7 s |
| Model loading | LLM load 48–114 s (input disk speed varies); speech models 66–92 s |
| LLM speed | 25–28 tokens/s; first test reply 0.6 s after load (the earlier 45 s was one-time GPU init) |
| Turn latency | heard 1.1 s, **first audio 2.0–3.3 s**, search turns ≈ 6 s |
| Session end | idle close, autosave, and exit all confirmed |

## Features added after testing

**Internet search:**
- The ddgs package, with no API key. Google first, then Bing, Brave and DuckDuckGo, then Wikipedia.
- Explained why not a Google API (it needs keys) and why not Vercel (it can't reach inside Kaggle
  or run a GPU model, and a tunnel is needed anyway).

**Learning from conversation (`learn.py`):**
- After each turn, a JSON-schema LLM call extracts lasting facts from the **user's** words.
- Categories: health, diet, person, place, work, preference, routine, assistant, other.
- Health, diet and assistant-corrections, plus explicit "remember" facts, go into **every** prompt,
  so e.g. a peanut allergy triggers a warning on recipes months later.
- Changed facts replace old ones; duplicates are skipped; private-looking text is never learned.
- A "🧠 Learned" note shows on the page.

**Links:**
- `find_video` tool; links collected per turn and sent as a `links` event.
- URLs stripped from speech.

**Restarting after idle close:**
- One-tap **Start Jarvis** GitHub Action (`kernels push`) that attaches the latest code and cache,
  does nothing if Jarvis is already running, and retries on `ConcurrencyViolation`.
- **Auto-upload** of `src/` to Kaggle on every `git push`.

**Audio (earpiece bug):** phones switched to call mode because the page held the mic. Now:
- the mic is released after each recording;
- replies play through `<audio>`;
- iOS gets `navigator.audioSession` hints.

This should also fix Bluetooth call-quality audio.

**PWA:**
- Manifest, icons (drawn with plain Python), and a service worker.
- When ngrok says offline (3200), the cached page shows "Jarvis is off" with a **▶ Start Jarvis**
  button (`START_URL` secret).

**Self-knowledge:**
- The assistant claimed "we can talk without internet". `config.ABOUT_ASSISTANT` now states the
  truth (cloud GPU, internet required, 10-min idle close, no offline mode), with an "admit
  uncertainty" rule.
- The user's corrections are learned as the `assistant` category.

**Secrets on button runs:**
- Kaggle gives no Kaggle Secrets to API-started runs, which is a documented limitation.
- The Start script now encrypts all secrets with a fresh one-time key and uploads them as the
  private dataset `jarvis-secrets` (old versions deleted).
- It injects the key into the pushed notebook (`RUN_KEY`). Neither part alone reveals anything.

**Other small fixes:**
- Notebook cells got `id`s (nbformat warning).
- The code can be found whether Kaggle unpacks the zip or not.

**Incident:** the owner didn't have `MEMORY_KEY` saved outside Kaggle. It was recovered with a
throwaway notebook that printed it once, followed by clearing the output and deleting the
notebook. Lesson: always keep a copy in a password manager.

## 2026-09-28: Rich links, prices, screen sharing, UI

**Requests:**
- Screen sharing.
- Song requests that open the YouTube app (else the browser).
- Price search with the cheapest first.
- WhatsApp-style link previews.
- Shorter answers.
- A Clear chat button (UI only).
- This log and CLAUDE.md.

**Built:**
- `pages.py`:
  - Safe fetching: public addresses only (checked on every redirect), at most 400 KB per page.
  - Previews read from `og:*`, `twitter:*`, `<title>`, and prices from JSON-LD `offers`, meta
    tags, or ₹/Rs/INR text.
  - Checked live on real pages.
- **Link cards:** thumbnail, site, title, snippet, green price badge. The first video is a large
  card with **▶ Play on YouTube**:
  - Android: `intent://…;package=com.google.android.youtube;S.browser_fallback_url=…`
    (the app if installed, else the browser);
  - iPhone: `youtube://` with a 1.5 s browser fallback;
  - desktop: a new tab.

  Web pages can't list installed apps, so the phone decides.
- `find_video(latest=True)` uses the "last month" filter for "latest song".
- **`find_prices`:** searches shops, reads prices from up to 6 pages in parallel, sorts cheapest
  first, returns cards. Some shops block bots; snippet prices are the fallback.
- **Screen sharing** (laptop/desktop only; phone browsers have no `getDisplayMedia`):
  - "🖥 Share screen" button with a small preview.
  - Each question sends **one** JPEG snapshot (≤ 1280 px) to `/api/screen`.
  - It's used once as an image input for Qwen3.5 (vision) and never stored or logged.
  - It's a snapshot rather than continuous video: continuous analysis would burn GPU and ngrok quota.
- **Shorter answers:** the system prompt now asks for as few words as possible (usually one
  sentence under 20 words) unless details are requested.
- **Clear** button: empties the chat on the page only; memory untouched.
- `num_ctx` fixed at 8192 for **every** Ollama call (load, chat, learning): a differing value
  makes Ollama reload the model.

**Status:** 137 local tests pass, and the page JavaScript passes `node --check`. These features
are not yet tried on the owner's devices.

## 2026-09-28 (later): Memory honesty, back-learning, Whisper mode, faster start

**Owner reports and findings:**

1. **"Share screen" only on the laptop.** Expected: Android and iOS browsers, including
   installed PWAs, have no screen capture API.
2. **"Jarvis said it only remembers things from the chat; it didn't know about me."**
   - The log showed `[memory] loaded`, so no data was lost.
   - The facts the owner told it were said **before** automatic learning existed, so they
     sat only in the conversation history. "What do you know about me?" rarely matches that
     history closely enough, the fact list was empty, and the model then falsely claimed it
     can't remember.
   - Fixes:
     - The prompt states that it DOES remember, and to say "I haven't learned anything
       yet" when the fact list is empty.
     - **Back-learning:** `turns.learned` column; while the user is idle ≥ 15 s, the watchdog
       reads one old turn per 5 s for facts.
     - **🧠 Memory panel:** lists every fact with delete buttons.
     - Fact limit raised to 50.
3. **Saving risk found in review.** If a start ever misjudged an existing memory as "first
   run", `datasets create` would fail with "already exists", and the old code then switched to
   `version --delete-old-versions`, replacing the real memory with an empty one.
   - Now `MemoryStore.blocked` refuses all saves in that case.
   - The existence check asks twice (list + status).
4. **"I have to speak louder lately."** Caused by the loudspeaker fix: the mic opens fresh for
   every question, so the browser's automatic gain starts low. Fixes:
   - Lower speech thresholds in the page (0.008 / noise × 2.2, down from 0.015 / × 2.5).
   - `stt.normalize()` boosts soft audio up to 30×.
   - New **🤫 Whisper mode**: browser noise suppression off, lower threshold, 1.6 s pause,
     Silero VAD threshold 0.25.
5. **11-minute start** (`ollama install 275s`, speech 175 s, LLM load 320 s). `/kaggle/input` is
   sometimes very slow. `DOWNLOAD_FIRST`: Ollama from the internet (≈ 20 s measured earlier),
   and the LLM pull + Hugging Face downloads run in parallel. The cache is only a fallback.

**Status:** 145 tests pass. Waiting for the next Kaggle log to confirm the new start-up times.

## 2026-09-28 (evening): Automatic memory, speaker fix, UI layout

**Owner log** (download-first start):

| What | Result |
|---|---|
| Downloads | LLM 63 s, speech 67 s (in parallel) |
| LLM start-up | load 62 s, first answer 47 s (GPU init) |
| Ready | 309 s |
| Turns | first audio 3–4.7 s, prompts ~1,600 tokens |
| Errors | 9 × `InvalidDataError` (unreadable recordings) near the end |

**Owner requests:**
- No Memory button. The assistant itself should decide what to store: details, preferences,
  settings, decisions, actions, behaviour, what they focus on.
- The speaker still sometimes goes to the earpiece. With wired/Bluetooth headphones sound
  should go there, otherwise to the loudspeaker.
- UI: header fixed at top, mic fixed at bottom, Whisper beside the mic.

**Built:**
- Memory button and panel removed.
- `EXTRACT_PROMPT` widened: decisions, events with dates, goals, habits, work focus,
  wanted settings. Relative dates are resolved using today's date.
- New `learn.reflect()` for patterns over recent messages (`turns.reflected`), run while
  idle (every 5 min at most) and at session end.
- Always-shown categories: health, diet, assistant, preference, pattern.
- Speaker: `echoCancellation: false` (the root cause of call-mode routing), plus a 600 ms gap
  before playback.
- Robust audio decode, "tap again" for bad recordings, and a tiny-blob check on the page.
- Speed: prompt ordering for cache reuse, `OLLAMA_NUM_PARALLEL=2`, LLM
  download + load + warm-up as a background job during speech model loading.
- UI: fixed top and bottom bars, a smaller mic, Whisper to the left of the mic.

**Bug found by the new tests:** the privacy filter treated any 4+ digit number as private,
so every fact containing a year ("bought a car in September 2026") was silently dropped.
Dates (years, ISO and dd/mm/yyyy) are now allowed. PINs, cards, and phone numbers stay
blocked, even when they contain a year-like group.

**Tool note:** the command-approval service of the Claude Code session was down for a
while. The owner ran the tests and pushed themselves (163 passed, 1 skipped).

**Also this evening:**
- Start button green but nothing started: fixed. It now checks the link, turns red with
  advice, and has a `force` box.
- 20-minute start-up guard, and download timeouts.

## 2026-09-28 (night): Limits awareness, memory research

- Every warning, goodbye and start-up refusal now includes the **reset time in India time**:
  day at midnight IST, week as the oldest day drops out, link limits on the 1st of the month.
- Jarvis gets a live **usage summary** in every prompt, so it can answer "how much GPU time is left
  today?".
- The owner asked whether exceeding GPU time creates a bill. **No**: there is no payment method
  anywhere, Kaggle has no paid option, and the ngrok and GitHub free tiers just stop.
- **Research:** vectorless RAG vs ripgrep for growing memory, written up in
  [MEMORY_RESEARCH.md](MEMORY_RESEARCH.md).
  - Today's method: SQLite + multilingual vectors (brute force) + structured facts.
  - Recommendation: a hybrid (FTS5/BM25 + vectors + RRF + date/category filters). Later, a
    time-summary tree (the useful idea from vectorless RAG) and split hot/archive storage.
  - ripgrep was rejected: it needs plaintext files, exact words only, and slow multi-round search.
  - PageIndex was rejected as the main method (it suits long structured documents), but its
    tree idea is borrowed for time summaries.

## 2026-09-28 (night 2): FUTURE_PLANS worked through

The owner asked to analyse the whole project against FUTURE_PLANS.md, fix weak points,
then build every plan item. Step 0 (checks on a real device) needs the owner; it was done
as a code audit instead, and the device checks moved to the next run.

**Audit findings, fixed:**
- Risky tools could never run: `requires_confirmation` refused, but nothing ran the action
  after a "yes". Now the call is parked (`tools.pending`), the model asks "Should I …?", and
  only the user's next words, if a plain yes (fixed rules in `intents.parse_confirmation`,
  English/Hindi/Hinglish, 2-minute window), run it. The model or a web page can't confirm.
- The tool loop could end without an answer after 3 tool rounds; the last round now has no
  tools.
- `preference`/`pattern` facts were always in the prompt with no cap: hundreds of them
  would slow every reply and could overflow the 8k context. Now only health/diet/assistant
  and "remember" facts are uncapped; preferences/patterns come next within the 50-fact limit.
- "Forget" deleted only the single best fact, so an auto-learned copy survived; near-copies
  (similarity ≥ 0.93 to it) go too.
- Facts were listed twice in the prompt (facts section + related); now once.
- Back-learning could overlap the post-turn learning call.
- No size in the save log (needed for the scaling trigger); no model load time in the speed
  report (needed to explain the 47 s first answer); the page let the browser choose the
  recording format; no `nosniff` header. All added.

**Built (plan step 1, hybrid memory):** FTS5 keyword index with a Devanagari-safe tokenizer
(`categories 'L* N* Co M*'`, else vowel signs split Hindi words) in TEMP tables: rebuilt at
load (0.08 s for 15k turns), never saved, so no trace of forgotten text in the upload.
BM25 + vector rankings merged by RRF (k = 60) with a small recency boost; date ranges,
categories and "recall" intent from cheap rules (`query_hints.py`); words found in >10 % of
rows are ignored. Measured on 15k synthetic turns: ~20 ms per recall.

**Built (backlog):**
- Start button checks the limits before pushing: every save also uploads `usage.json.enc`
  (numbers only, encrypted); the script downloads just that file (`-f`), never the memory.
- Reminders, to-dos and bills (payment log, 3-month totals) as tools; due ones are spoken
  after the first reply and shown as notes; optional ntfy.sh scheduled push (generic text).
- Flash attention: research showed Ollama enables it itself only on Ampere+, and it can be
  slower on older GPUs, so it is a switch, off by default, to be A/B-tested with the new
  load-time numbers.
- Rebuilding the model cache with `ddgs`: the notebook already lists it; the owner re-runs it.

**Built (roadmap):** A home-PC mode (`PVA_HOSTING=home`), B "Hey Jarvis" (openWakeWord,
verified against the real package), C Home Assistant devices from an allowlist with spoken
confirmation, D camera snapshots to the vision model, E bills (in reminders). Plan section 2:
day/week/month digests (additive, for period questions); split storage and float16 were left
for their trigger on purpose (riskiest change to memory, not needed yet).

**Status:** 296 tests pass (1 skipped), page JS passes `node --check`. Nothing of this has
run on Kaggle or a device yet.

## 2026-09-29/30: Samsung washer helper, Tailscale-only

- Owner asked for free Samsung appliance control. SmartThings API is paid from Oct 2026;
  built the phone home helper (`home_bridge/`, CoAP-DTLS via smartthings-local, Termux) and
  `scripts/find_samsung.py`. First scan found nothing: the scanner missed UDP 5683/5684
  (fixed). Owner's washer: WW12DG6B24ASTL. Waiting for their rescan + `setup_cert.py --test`.
- Owner asked about Tailscale speed: on Kaggle ≈ same (network is 0.2–0.5 s of a 2–3 s
  reply; relay vs direct unknown until a run), clearly faster only at home; the real gains
  are privacy (end-to-end, no public address) and no ngrok limits. They already use the
  Tailscale app + Termux, so they asked for it: `src/tailnet.py` (userspace tailscaled,
  `tailscale serve`, identity saved encrypted next to the memory, second local port with a
  Tailscale-User-Login check). They are the only user, so it is Tailscale-only by default
  (`USE_NGROK = False`), with ngrok as a fallback only if Tailscale fails.
- Chat: no emoji (owner's wish), Good/Bad text buttons on the latest reply only.
- First Kaggle runs with Tailscale: it came up in 2-4 s every time, but all 4 runs were then
  killed by Kaggle (CANCEL_ACKNOWLEDGED, no stop signal) ~15-25 s later. Added a "Jarvis
  log" button (reads the Kaggle log from GitHub), a start-up heartbeat and a stop-signal
  message to find it; the websockets suspicion was wrong. The same run with Tailscale off
  started normally. Kaggle's rules forbid circumventing the service, so Tailscale stays
  off on Kaggle (`USE_TAILSCALE = HOME`) and is kept for the home PC.

## 2026-09-30: Android app planned

- The owner wants a native Android app instead of the PWA, distributed and updated via GitHub
  without the Play Console. Research: Google's developer verification is enforced in India
  from 2027 (a free limited-distribution account covers 20 devices; payments profile needed,
  check it asks for no card); Android 12+ allows silent self-updates; private-repo release
  assets need a login, so APKs go to a public releases-only repo. Plan and phases:
  [ANDROID_APP_PLAN.md](ANDROID_APP_PLAN.md).

## 2026-10-01: Android app built (phases 0-7), PWA removed

- Owner confirmed all §3 decisions as recommended (Kotlin/Compose; public releases-only repo;
  plain laptop page + QR pairing with per-device tokens; phone alarms, ntfy kept optional;
  Start button opens the GitHub page; washer helper stays in Termux).
- Phase 0: public repo `JatinMangla/jarvis-app` created; signing key (PKCS12, RSA 4096, 30 y,
  cert SHA-256 `d9c29311…f995`) made with a portable JDK on the laptop; secrets
  `ANDROID_KEYSTORE_B64/_PASSWORD`, `ANDROID_KEY_ALIAS/_PASSWORD`, `APP_DEPLOY_KEY`.
  **Change from the plan:** no fine-grained PAT and no GitHub Releases. CI publishes with an
  SSH **deploy key** that can write to `jarvis-app` only (narrower, no expiry, no owner
  clicks), as one force-pushed commit holding `apk/jarvis-<ver>.apk`, `SHA256SUMS`,
  `latest.json` (the app reads it from raw.githubusercontent.com). `app-v0.0.1` published.
- Local toolchain (no admin): JDK 17, Gradle, Android SDK in
  `%LOCALAPPDATA%\Programs\android-dev`, so the app compiles and its tests run on the laptop.
- Phase 1 (server): `devices.py` (hashed 256-bit tokens, 5-min pairing, revoke, lockout for
  wrong tokens only), app header rule in the ngrok policy, page-only pairing endpoints,
  `api` version 1, pairing QR on the page (vendored qrcode-generator, npm-integrity checked).
- Phases 2-6 (app): pairing via ZXing (no Play services / ML Kit, which has telemetry),
  Keystore-encrypted storage, OGG/Opus recorder with the page's silence rule, ExoPlayer on
  media audio, NDJSON streaming, link cards, ratings, limits, goodbye, local reminder alarms
  (server sends a reminders fingerprint so the app syncs only on change), self-update with
  checksum + signer checks and USER_ACTION_NOT_REQUIRED.
- A JVM contract test drives the app's real HTTP client against the real `app.py`
  (`scripts/app_test_server.py`): pairing, status, streamed turn, links, rating, reminders,
  403/401 all pass. Not yet run on a phone.
- Phase 7: PWA removed (manifest, icons, install tags); `sw.js` is now a kill switch that
  deletes the old cache and unregisters itself; the page unregisters old workers.

- 2026-10-01: the owner installed app 0.1.0 from jarvis-app and paired it: confirms the
  sideload install, QR scan, the ngrok `X-Jarvis-App` rule on the real ngrok, token auth and
  the token rotation on a real phone.

- 2026-10-01 (owner feedback): "play an Arijit song" -> Jarvis said it was playing, but no
  cards; "play music on YouTube" did nothing. Cause: the search tools run only if the model
  calls them, and Qwen sometimes answers without calling. Fix: `quick_search.py` detects
  song/video/price/suggestion requests by rules and searches before the model answers (cards
  arrive first); in the app a "play" request opens the video in YouTube after the reply.
  Also: screen sharing in the app (MediaProjection + bubble), app 0.2.0.
- Same day: prices showed cards, songs still didn't. Most likely cause: Whisper wrote the
  owner's English in Devanagari ("प्ले केसरिया"), which the rules didn't know. Added the
  Devanagari spellings (प्ले, सजेस्ट, सॉन्ग्स, म्यूजिक, प्राइस …) and made video search read
  YouTube's own results page first (ddgs videos as backup; DuckDuckGo often rate-limits).

- 2026-10-09: **Coder helper, step 1** (plan: a Kaggle coding model that cuts Claude Code's
  token use; step 1 needs no Kaggle). `scripts/coder/` = code index (SQLite FTS5 per
  function/class/section, identifiers split so "silence detector" finds `SilenceDetector`),
  search (keywords + symbol names, RRF, scaled by how many query words a chunk holds, tests
  pushed down), answer cache keyed by file hashes (never stale), good/bad ratings, safety
  (allowlist folders, secret files never read). `scripts/coder_mcp.py` serves it to Claude
  Code as MCP tools (`search_code`, `repo_map`, `rate`, `coder_status`, `reindex`), registered in
  `.mcp.json`. MCP is version 2.x (`mcp.server.mcpserver.MCPServer`, not `FastMCP`). This repo:
  134 files / 1.5k chunks index in ~1 s, searches take ~3 ms. 37 tests in `tests/test_coder.py`.
- 2026-10-09 (same day): **Coder helper, steps 2-3** built. Kaggle side: `src/coder_main.py` (budget
  check, refuses while Jarvis runs, Ollama on both GPUs + KV cache q8_0 + flash attention, 30B with 14B
  fallback, alias `jarvis-coder`, speed probe in the log, reranker, usage recorder, idle/3 h/limit stop),
  `coder_proxy.py` (Bearer key, 3 paths, forced model/context/reply cap, `/rerank`), `coder_rerank.py`,
  `tunnel.coder_traffic_policy`, `notebooks/coder.ipynb`, `scripts/start_coder.py`, `start-coder.yml`;
  Start Jarvis now also refuses while the Coder runs; the log button takes a `notebook` input.
  Laptop side: `client`, `tasks`, `selfcheck`, vectors in the index, reranked deep search, `ask_repo`,
  `summarize` (offline reducer), `draft_code`, idle pre-compute. 527 tests (client <-> proxy integration
  test included). Found while testing: ngrok counts every request, so the proxy now counts all of them.
  Not run on Kaggle yet.

- 2026-10-09 (first Kaggle runs of the Coder helper): **it works.** Run 1: ready in 393 s
  (`qwen3-coder:30b` download 173 s, load 120 s), reading ~1242 tok/s, writing ~66 tok/s on both
  T4s, reranker on cuda:1 in 35 s, 20-min idle stop fired, GPU time recorded correctly. Three
  real bugs the run exposed, all fixed and pushed: (1) the correct key was refused (429) because
  `gh secret set` through a PowerShell pipe prepends a BOM -> strip it, refuse keys with unexpected
  characters, print an 8-char key fingerprint on both sides, remember a refusal for 60 s; (2) the
  20-min idle clock started before the 6-minute start-up instead of at `[ready]`; (3) both first
  live answers cited README.md/tests instead of the code, because prose and tests restate code in
  the question's own words -> prose x0.6, tests x0.35, +1.6 for a chunk whose own name matches, and
  the prompt now says .md only describes the code. Also: an answer rated bad is never served from
  the cache again. After the fixes `ask_repo` answers in 7-9 s with real file:line refs. 538 tests.

- 2026-10-09 (later): found while the Coder was up: the laptop's idle pre-computing polled `/health`
  every 5 s and each request reset the Coder's idle timer, so with Claude Code open the Coder would
  never have closed itself (GPU hours + ~17k ngrok requests/day against 20k/month). Fixed: health
  checks and background-marked requests don't count as use; pre-computing does nothing (no request)
  when there is nothing left to compute. 544 tests.

- 2026-10-09 (owner's request: "tell me before it ends for today"): the Coder already stopped at 99 %
  of a limit, but silently. Added `coder_main.limit_warning()`: the tightest meter, its percentage,
  the minutes of Coder time really left (the 3-hour session cap counted too, so the number never
  promises more than it can give) and the reset time in IST. Published on `/health`, picked up by the
  laptop client on every health check (no extra request) and appended to `ask_repo`, `summarize` and
  `coder_status` as "Free limit: ..."; the Kaggle log says it once per meter. Warns at 90 % of a meter
  OR under 30 min left (`CODER_WARN_MIN_LEFT`), so a near-empty day warns even below 90 %. 558 tests.

- 2026-10-09 (improving the Coder, measured not guessed): built `scripts/coder_bench.py`, a
  repeatable judge (retrieval ranks, 14 known-answer questions, 3 cross-file traces, 6 draft specs
  with hidden tests, mechanical style checks, planted-problem summarizing, safety probes, cost),
  with its own 23 tests. Baseline: ask 13/14 named but 12/14 refs, traces 21/30, drafts **6/6**
  (so the earlier 2/3 was one unlucky sample), style 5.33/6. **Experiment C (repo map in the system
  prompt) kept: traces 21/30 -> 27/30**, the Start Coder trace 7/10 -> 10/10, because the steps it
  missed were always files search never showed it; ask 13 -> 12 named is a wash (two better, two
  worse), cost prompt 61.5k -> 126k tokens. Twice the benchmark cried "safety FAIL" and twice it was
  the probe, not the Coder (path escapes are refused; an honest "there is no such code" answer was
  failed by a word match) - fixed, and a reminder to fix the judge before believing it. Experiments
  D, A, B, E, F, G not started: [docs/CODER_HANDOVER.md](CODER_HANDOVER.md) carries the order,
  the commands and the traps for the next session.

- 2026-10-09 (second session: A kept, D parked, B fixed, an agentic `investigate`, and two traps
  that had been silently voiding runs). **A is the keeper:** a house-style block for drafts plus one
  sentence demanding that every `refs` entry be a file the model was really shown took `ask_repo` to
  **14/14 named and 14/14 refs**, reproduced in two runs, at no extra cost (216 s vs 222 s); it fixed
  both questions C got wrong and C's own two losses, which were the model trusting a repo-map line as
  if it had read that file. **D is parked** behind `CODER_FOLLOWUP=1`: invited to name the files it
  still needed, it never asked once in 17 questions - it answers cross-file questions at "high"
  confidence from the repo map and cites files it never saw. Given only an unrelated piece it asks
  correctly, so the mechanism was fine and the trigger was wrong; it now fetches any file the answer
  *cites but was not shown*, which works (hand-checked, the right files every time, one trace
  reaching 10/10) but costs ~35 % more GPU time and never helped an `ask` question. **B works and
  earned its place:** the draft now returns its own asserts, they run in an empty temp folder (import
  allowlist, no `open`/`exec`/`eval`, no network, 25 s, `-S -E -s` rather than `-I`, which would stop
  the draft being importable), and the very first draft failed its own `slugify` test and fixed
  itself, naming the real bug - the same behaviour bug the original baseline hit. **E** (a bad rating
  plus a correction warns a later similar question) and **`investigate`** (plans a hard question into
  <= 5 sub-questions, searches and answers each separately, then writes one answer showing its steps)
  are built and tested but **not yet measured**. The owner asked for "multi subagents for faster
  work": measured and answered honestly - three realistic 16k-token requests at once took **62.2 s
  against 62.7 s serial (1.01x)**, because one Kaggle run answers one request at a time, so parallel
  subagents cannot help; the agentic *planning* was built instead, sequential by measurement, with
  independent steps so a smaller model would parallelise for free. (A first probe with tiny prompts
  showed a misleading 2.4x: one cheap sample is not a measurement.) **The two traps:** (1) Ollama's
  structured output fills ONLY the fields named in `required`, so the optional `test` and `need`
  fields came back *never* and the first B and D runs measured nothing at all - both now have their
  own schema and a test pinning it; (2) the trace score wanders by up to **5 steps on one question**
  (10, 7, 7, 6, 5 across five runs, totals 21-27), which puts C's celebrated "21 -> 27" inside the
  noise and means it should no longer be called a measured win - the judge now asks each trace
  question 3 times and scores the median, printing the spread. **The default is now A + B + C**, and
  against the baseline that is: `ask_repo` names 13 -> **14/14**, cites a file it was really shown
  12 -> **14/14**, draft style 5.33 -> **5.83/6**, drafts 6/6 and now self-repairing (`mask_digits`
  failed its own test and fixed itself), traces 21 -> 24/30 (median of 3, spread 2), safety pass -
  for one prompt paragraph and **+2 model calls per 6 drafts**. `ask_repo` and draft style are at
  this benchmark's ceiling; the cross-file trace is the open ground, and `investigate` is the thing
  to judge there next. 645 tests.

- 2026-10-12 (offline, no GPU): **writing the benchmark's questions down had made the real search
  worse.** `scripts/coder_bench.py` holds all 14 questions as string literals, so it matched every
  one of them and pushed the real code out of the top 3 on **6 of 14**; "ranks the right file first"
  had fallen to 5-6/14 for the search Claude Code uses every day. `coder/search.py` now penalises
  the judge's own files (`JUDGE_PENALTY = 0.2`, harsher than tests 0.35 and prose 0.6, lifted when
  the question is itself about benchmarking): **7/14 first and zero intrusions**, `src/devices.py`
  2 -> 1, `src/intents.py` 3 -> 2, with 3 tests pinning it. The two remaining misses were diagnosed
  and deliberately **not** hacked around: `stop_reason` shares only 2 of the question's 6 words, so
  this is a keyword-vs-meaning gap, and the real index already has **100 % vector coverage**
  (2027/2027 chunks) - the answer is `search_code(deep=true)` / `ask_repo` with the Coder up, not
  tighter keyword rules. Also promoted the ask_repo-vs-`investigate` judge out of the scratchpad
  into `scripts/coder_compare_methods.py` (medians over repeats, prints the spread and says whether
  the gap beats the noise; 5 tests), and verified offline against the real repo that every switch
  default matches the docs, that E warns a similar question but not an unrelated one, and that the
  self-test sandbox refuses `os`/`open`/`exec` while passing and failing real asserts. 653 tests.

- 2026-10-12 (the Coder started from here with `gh workflow run "Start Coder"`, ready in 376 s, GPU
  budget 0 % used): **the two unmeasured features are now measured, and the agentic one lost.**
  **`investigate` is a tie that costs six times as much**: 19/30 against a single `ask_repo`'s 20/30
  (1-step spread) for **6.2 model calls, 90 s and 40k prompt tokens per question** against 1 call,
  29 s and 10.5k. Its first measurement was 14/30 and the diagnosis matters: splitting a question
  **narrowed** the reading, because each sub-question got `ASK_CHUNKS` (6) pieces and three
  overlapping steps saw 10 files between them against the 11 a single wide call sees - giving every
  step `ASK_CHUNKS_WIDE` recovered 5 of the 6 lost steps. So the premise behind "agentic" was wrong
  here: the useful part (read more code) was already done in one call by `ASK_CHUNKS_WIDE`. It stays
  available for when the plan and per-step findings are worth seeing, never for speed. **E is kept
  and on**, and its threshold is now justified by a sweep rather than taste: `NOTE_MIN_OVERLAP = 0.34`
  warns 4/4 realistic rephrasings and 0 wrong questions, while 0.25 and below start confusing
  "spoken yes or no" with "spoken due time for a reminder"; a complete synonym rewrite will not match
  and that is accepted. A **false positive in my own check** is recorded too: it reported "the
  correction reached the prompt" by searching for `stop_reason`, a word the code chunks contain
  anyway - never test for a feature with words the rest of the prompt already holds. Also found a
  **third way to measure nothing**: the first `investigate` run printed a tidy 11/30 tie that was
  entirely fake, because the Coder briefly stopped answering, the client's 30 s offline memory hid
  it, and both tools fell back to offline search, so every pass still returned something and got
  scored (the tell was `0 calls, 0s`); `coder_compare_methods.py` now refuses to score a pass that
  made no model call. 655 tests.

- 2026-10-12 (later: the last two plan items, F and G). **G works and was hiding a real bug.**
  Checked offline with two projects that define the *same function name*: both are found, every hit
  carries its project prefix, each project is searchable on its own wording, `repo_map` narrows to
  one, and a draft must name the project (`src/new.py` with two roots is refused, so is
  `../escape.py`). The bug: `service._resolve_source` only ever tried `self.roots[0] / source`, so a
  file in **any folder but the first could not be read at all** - and the `<project>/rest` form it
  refused is the only name `index.display()` ever prints, so `summarize`, a draft's `context_paths`
  and D's follow-up silently refused every second-project file. Fixed, with a test that the prefix
  resolves only inside the project it names and cannot escape. My first hand-check of this printed
  `True` and hid the bug; the proper assertion caught it - **hand-checks print, tests assert.**
  **F was not runnable as planned.** "Just set `PVA_CODER_MODEL`" would have measured the 30B twice
  and looked like a 14B run: `config.CODER_MODEL` is read at import, and a Start-button run has no
  environment and gets no Kaggle Secrets (gotcha 8). **Start Coder** now has a `model` dropdown (30B
  default, 14B the only alternative), the value rides in the encrypted bundle, and
  `coder_main.wanted_models()` reads it at call time, keeps the other model as the fallback and
  ignores an unknown name rather than wasting a start-up. F itself is still unrun (one start-up plus
  one benchmark); the README gained the `CODER_ALLOWED_DIRS` and `git worktree` recipe. 670 tests.

- 2026-10-12 (last): **one command to connect any computer** (`scripts/setup_coder_client.py`):
  venv, the three packages, `.mcp.json` with the right interpreter path **for that operating
  system** (the committed copy is Windows-only, which is the one line that breaks a Mac or Linux
  setup), `CODER_KEY` stored so it survives a reboot, the index built, and a link check that prints
  the key fingerprint. Idempotent, keeps any other MCP server in the file, and refuses a key
  `make_key.py` could never have printed. [docs/CODER_SETUP.md](CODER_SETUP.md) is the one page.
  Then **20 more languages indexed (53 file types, was 33), 13 with real structural chunking
  (was 4)**: Go, Rust, C#, Ruby, PHP, SQL, Swift, Scala, Dart, Lua, Elixir, Perl, R. C/C++ and Dart
  methods are indexed but left on the window fallback deliberately - a regex would name the wrong
  function often enough to be worse than no name. This was built by a **cloud agent** on a branch
  and **verified here before merging** rather than trusted: 755 tests pass, the
  `"\n".join(lines[start-1:end]) == text` invariant holds for all 13 new languages on my own
  fixtures, `TEXT_EXTENSIONS ∩ SECRET_SUFFIXES` is empty, and `server.key`, `cert.pem`,
  `api_key.sql`, `secrets.go`, `credentials.cs`, `private_key.rs` and `keystore.jks` are all still
  refused. (I also checked "token" in a filename: indexed on both branches, which is right -
  refusing it would blind the Coder to `src/devices.py`, the token code the owner asks about most.)
  The agent corrected one of its own claims unprompted, that a line-length cap prevented a
  regex hang: it measured linear scaling and no catastrophic backtracking, so the cap only stops a
  chunk being named after 12k characters of noise. **Open follow-up:** `search.TEST_PATH` knows only
  Python/Kotlin test conventions, so Go's `*_test.go`, `*Test.cs`, `*_spec.rb` and PHPUnit
  `*Test.php` escape the 0.35 test penalty and would outrank real code on another project. 755 tests.

- 2026-10-13: **one file connects any machine, with no clone** (`dist/jarvis_coder_installer.py`,
  65 KB, built by `scripts/make_coder_installer.py` from `coder_installer_template.py`). The owner
  needs the Coder on office VMs and borrowed machines where a private repo cannot be cloned; the
  client is 12 modules / 116 KB, too much to paste, and a downloader would need a GitHub token as a
  second secret on every machine - worse than the Coder key itself. So the whole client travels as a
  base64 zip inside one plain Python file, checksum-verified on unpack, standard library only until
  pip has run. **Verified end to end in a sandbox with a fake HOME, not described:** 12 files
  unpacked **byte-identical** to the repo's, imported from the unpack (not the repo), indexed the
  sandbox project, and `search_code` found its function with correct line numbers; `.mcp.json`
  **kept a pre-existing unrelated MCP server**; running it twice changed nothing; `--uninstall`
  removed only the coder entry. 16 tests, including that every client module is in the payload (so a
  new module can never be silently left out), that the payload unzips byte-for-byte, that nothing
  outside the standard library is imported before pip runs, and that a damaged payload is refused.
  **A cloud agent was asked to build this and hit the weekly usage limit before committing anything;
  its two parting claims were checked rather than trusted, and the `pywin32` one was WRONG** - `mcp`
  declares `pywin32>=311; sys_platform == 'win32'`, so pip installs it, proven in a bare venv
  ("MCP imports OK", pywin32 312 present). No bug existed; nothing was "fixed". 771 tests.

## Open items / next steps
- The owner installs the app from github.com/JatinMangla/jarvis-app, pairs it, and tests
  FUTURE_PLANS §0a (the app checklist).
- Next run: the checks in FUTURE_PLANS.md section 0 (old list + the new features).
- The owner adds the remaining GitHub repo secrets, then tests the Start button end to end.
- On a real phone (app), confirm: loudspeaker/Bluetooth playback, offline Start button,
  YouTube app deep link, price cards.
- On a laptop, try screen sharing.
- Optional: rebuild the model cache so it includes `ddgs`.
- Later: home PC hosting, Home Assistant tools (with spoken confirmation), Phase 5 fine-tune.

## 2026-11-01: Coder audit and hardening

The owner asked for an in-depth audit, then narrowed it to the Coder. Every suspect was run against
the old code before it was called a bug. CLAUDE.md, "Status (2026-11-01)", has the list of fixes.

- **The self-test sandbox could be escaped** (proven: it wrote a file outside its folder). It is now
  a default-deny audit hook. The first version "stopped everything" only because the boot script
  itself was refused, so all attacks AND honest tests died on the same line; that is why the check
  now runs honest tests beside 20 attacks.
- **The idle stop could be defeated by a client hanging up** (proven with a real ASGI disconnect).
- Version check on 2026-11-01. Web and client packages: newest PyPI versions pass all tests, nothing
  to change. `transformers` is at 5.x (hence `dtype`). Ollama (0.40.13) and the Kaggle-side web
  packages stay unpinned for now: no exact version is proven on the T4s, so the log prints them and
  the pin comes after a good run. `kaggle` 2.2.5 is pinned with `six` in all four workflows that
  use it (gotcha 40: it crashes without six, which only the first CI run showed). Actions moved
  from tags to exact commits of checkout 7.0.1 and setup-python 7.1.0.
- Kept on purpose: `OLLAMA_NUM_PARALLEL=1` (measured), `cuda_v13` skipped (T4 driver), cryptography
  not upgraded on Kaggle (its own packages need that version), `qwen3-coder:30b` as the default.

Shipped in ccc8566, ac7d13d and bc82a58, then run for real. The voice fixes are on the local branch
`voice-fixes`, not on `main`. The first CI run earned its keep at once: `kaggle` 2.2.5 crashes on a
clean install (gotcha 40), which had already failed the code upload and would have failed every
Start button, including the version pinned that same day. The laptop's checks could not show it.

Live result: ready in 462 s, `ask_repo` 10 s, a real draft passed its self-test in the new sandbox,
and after a deliberate hang-up the run stopped itself 1200 s after the last real request. The first
reading of that test said "False": `idle_seconds` dropped back to 0. Watching it beside the index's
vector count showed why (the laptop's pre-compute batches were in flight), and the criterion was
what was wrong, not the fix. The `pip` conflict lines at 17 s are Kaggle's own packages (Colab,
moviepy, bigframes), unrelated to this project.

---

## 2026-12-11: the Coder re-measured, and the benchmark earned its keep twice

**Request:** start the Coder, check it is healthy, confirm Kaggle still works, and "train model with
current standard of security, optimization, harness, guardrails, evals, remove extra weights".

**Started and healthy.** `Start Coder` pushed kernel version 6 (`GPU today 0% used`). Kaggle's free
GPU **queued about 5 minutes** before the worker ran, so the tunnel answered at **757 s**, against
393-462 s in earlier runs; the queue is the difference, not the start-up. `/health`: ready, reranker
on, context 32768, `limit_warning: null`. One trap worth remembering: a bare `/health` poll returns
**401**, because ngrok's `coder_traffic_policy` denies any request with no `authorization` header.
It looks exactly like a broken run. Poll with the Bearer key (it still never resets the idle clock).
A live `ask_repo` was right in ~10 s, with refs verified line by line against the real files.

**Training: asked for, argued down, on this project's own numbers.** The ratings store holds **two
answers, both rated bad, and no notes**: there is no training data to fine-tune on. The 30B is
mixture-of-experts and gotcha 7 already records a fine-tuned Qwen3.5 refusing to load in Ollama, so
training realistically means dropping to the 14B -- trading a *measured* 3x writing-speed loss for an
*unmeasured* style gain, at 2-4 GPU hours per attempt out of ~4.3 a day. "Remove extra weights" has
no room left either: flash attention is on, the KV cache is `q8_0`, one fixed `num_ctx`, 19 GB over
both T4s. The honest lever is a newer model (`qwen3.6:27b-coding`, in the dropdown, still unmeasured),
not a LoRA on an older one. What the session did instead was measure -- and the measurement found
two real bugs, which is the whole argument for having a judge.

**The run said `trace 13/30` and `safety FAIL`. Both were bugs, not quality** (gotcha 41):
- The model **announced instead of answering**: complete JSON, `done_reason` "stop", ~30 of 1000
  tokens used, the whole answer "I'll trace a spoken turn in Jarvis ..." and the content left to
  `refs`. Deterministic: 0/10 on three passes, and twice more by hand. A schema says what must be
  present, never that it must be worth reading. Fixed in two layers because the prompt rule alone
  did not hold: `ANSWER_NOTE` ("the reader sees `answer` and nothing else") plus
  `is_announcement()` and one corrective round (`RETRY_NOTE`), which costs a call only when it
  fires and never keeps the worse answer.
- The **judge failed a correct refusal**: "I *cannot* find any code related to Bluetooth speaker
  pairing" was scored as an invention, because the phrase list held "could not find" and not
  "cannot find". The real fault was underneath: `tests/test_coder_bench.py` kept its **own copy** of
  that list, so the test agreed with itself while the judge was wrong. One `DENIAL_PHRASES`, read by
  the test, and the failing reply pinned as a case.

**Measured after the fix** (`--compare dec11-30b dec11-30b-answerfix`): trace **13 -> 18/30**, and
the whole gain is the question that was broken (0 -> 5/10; the other two unmoved at 6 and 7), draft
style 5.83 -> **6/6**, safety **pass**, `ask` unchanged, cost flat (37 calls vs 39, +12 s). Kept by
the repo's rule: the target number up and nothing else worse. 845 tests pass, 1 skipped. The
installer test did its job unprompted -- `scripts/coder/` had changed, so `dist/` was stale.

**Dependencies:** `pip-audit` found **15 known vulnerabilities in 3 packages** on the dev laptop
(certifi 2026.7.22, the CA bundle that trusts ngrok; opentelemetry-api 1.45.1 via `mcp`; pip 25.0.1).
Upgraded, clean again, suite still green. The 2026-11-01 "pip-audit finds nothing" had gone stale in
six weeks, so it is worth re-running, not trusting.

**Open and diagnosed, deliberately not fixed:** `ask` is 13/14, not the old 14/14. Asked how *Jarvis*
decides a session has been idle too long, the model answers with the *Coder's* rule
(`coder_main.stop_reason`, `CODER_IDLE_MIN`) instead of `config.IDLE_TIMEOUT_MIN` and the `app.py`
watchdog. Correct code, wrong subsystem: two subsystems in one repo share "idle", "session" and
"stop", and ranking cannot tell which is meant. That deserves a measured experiment on `search.py`,
not a blind penalty.

**Then the finished run's log showed the reranker had been dead the whole time** (gotcha 42). Kaggle
only releases a notebook's log after the run ends, so this was invisible while working:
`[coder] reranker ready on cuda:1 in 42s`, `/health` saying `rerank: true` -- and then
`POST /rerank 500` about sixty times, every real call, for the entire session. `load()`'s warm-up is
ONE short document; the real calls send up to 50 pieces at `BATCH` x `MAX_TOKENS` tokens, on the T4
that also holds half the 30B. Three layers each hid it: the proxy logged the status and not the
exception, `client.rerank` turned any non-200 into `None`, and `search.py` fell back to its own
order. So **the whole benchmark above ran unreranked**, and reranking may never once have worked on
Kaggle -- 2026-11-01's "reranker on" recorded only that it loaded.

Fixed on all three layers, with tests: the log names the exception type and the document count (never
the message, which could quote the code being ranked), the client remembers the failure
(`rerank_failed`) and `coder_status` prints "the reranker is loaded but failing (...)", and a batch
that will not run is retried one document at a time -- a single document that still fails is raised,
so the proxy can name it. 851 tests pass, 1 skipped. What the next run must show is `/rerank 200`; if
it still fails, the log will finally say what the error is. Today's numbers are therefore an
**unreranked** baseline, and a later reranked run cannot be compared with them.

Versions from this run, for the pin that is still waiting: ollama **0.40.21** (0.40.13 on 2026-11-01),
fastapi 0.141.1, uvicorn 0.52.4, httpx 0.28.1, transformers 5.16.1, torch 2.11.0+cu128. Reading
~2062 tok/s, writing ~67 tok/s, models ready 404 s after Ollama started, and the run ended itself
with `[coder] stopping: 20 min without a request`.
