# ZeroSpace for macOS

ZeroSpace connects Codex on your Mac to local tools and messaging. R296 is the current installer for Apple Silicon. Its minimum target is macOS 14.

## Install

Open the Codex desktop app and sign in to the profile you want to use. A confirmed ChatGPT Free or Go plan is currently unsupported for new installations. Run the installer as your own macOS user.

**With Codex**, paste this request:

> Install ZeroSpace on this Mac. Read https://github.com/alohapeople/zerospace.dot, follow the Install section and open the installation window for me.

**In Terminal**, run the following commands. They save the launcher in Downloads, verify the release and open the installation window.

```sh
mkdir -p "$HOME/Downloads" &&
curl -fL --proto '=https' --proto-redir '=https' https://raw.githubusercontent.com/alohapeople/zerospace.dot/main/install.sh -o "$HOME/Downloads/zerospace-install.sh" &&
/bin/sh "$HOME/Downloads/zerospace-install.sh"
```

Choose **Install** and follow the prompts. macOS may ask you to grant permissions for the services you choose. When you choose to continue onboarding, Zero starts setting up your shared Space and importing your ChatGPT memory report.

## Update

Use this public repository for both installation and updates. Starting with R232, you can check the published version without installing it:

```sh
"$HOME/Library/Application Support/ZeroSpace/bin/zerospace" doctor update --check --json
```

ZeroSpace uses its model gateway to supply shared instructions, the conversation role, the local time zone and any enabled profile and preferences from the workspace wiki. ZeroSpace refreshes this context when a new turn starts, including messages from other conversations. It also preserves tool calls and replies when Codex continues an interrupted conversation. Direct Codex sessions with the gateway disabled do not receive these instructions.

For local Ollama tasks, ZeroSpace keeps a single copy of the original assignment when Codex shortens the conversation. Models loaded indefinitely stay in memory after a request. Temporary loads follow the Ollama server settings.

ZeroSpace lists every local Ollama chat model currently loaded in memory. After loading or unloading a model, check `ollama ps` and run `"$HOME/Library/Application Support/ZeroSpace/bin/zerospace" model-gateway status`. An open Codex session may keep the old list until its next refresh. Reopen the picker on the connected Mac or phone after that refresh.

Scheduled messages use the same delivery path as internal messages. If a connection fails before transmission, ZeroSpace can retry with the same reference. If delivery is uncertain, it checks for the original message before taking any further action. Cancelling a Dot pairing message before transmission now frees the pending slot immediately.

R279 separates Task, routine and pending-item state from conversation-log ingestion. Its data service provides queries and reporting for this state. It also refreshes the model gateway and the workspace role guides.

R280 improves Task watch updates for local turns and prioritizes remote conversations that have never been read. Task data reports evidence references and participant log paths, so Watch can expose them without reading log content. It also aligns tools in Task-opened conversations with the desktop app, stops Claude retries after quota exhaustion, correctly delivers changed desktop notes to Claude, handles Antigravity tool requests and cache token reporting, and reports an error when an Antigravity turn ends without a response.

Service recovery now tolerates heartbeat timestamps changing while the supervisor state is otherwise unchanged.

R281 corrects app-server selection, reports unapplied Task close requests, requests complete Antigravity tools and preserves Antigravity sessions across turns. It updates Claude quota reading, warns about small local-model context windows without blocking, verifies openings of models without effort levels, creates participant log files at registration, and identifies agent-authored first messages. A repeated close notice can still occur if the earlier signal cannot be removed or maintenance sees the creation/removal interval; in normal operation only the latest request is announced.

R282 preserves the selected context window before gateway startup, groups local models at the end of the picker, prevents retries for Claude length rejection, adds OpenAI quota observations to Intelligence, and provides read-only license and user data in Watch. The marked model catalog remains valid for up to 30 days without the gateway subject to Codex cache identity checks. Quota follows Status for the latest readable observation; if the bounded read cannot establish it, no quota is shown. Unreadable records can be skipped by both paths, an accepted limit. Among agent conversations, only Zero reads user contact details.

### R283: Local models and Tasks

**Local models**

- ZeroSpace includes its own local engine for GGUF models and supports oMLX for MLX models. Ollama and Atomic Chat remain available. The selector groups all four local providers at the end as `Zerospace · name`, `Ollama · name`, `Atomic · name` and `oMLX · name`.
- The Local Models skill replaces the Ollama skill and covers all four providers. For the built-in engine it guides model recommendations for the Mac, downloads from Hugging Face, memory estimates, loading, tuning, removal and engine updates. It accounts for other loaded local models when assessing available memory.
- Existing GGUF files can be registered in place without copying them; Ollama safetensors files cannot be used with the built-in GGUF engine. The built-in engine keeps one model in memory, unloads it after five minutes by default, and can save prompt readings on disk with shared cache pruning.
- A dedicated Job can use any of the four local providers. It receives the current assignment and its tools, without ZeroSpace instructions or previous assignments.
- With reasoning set to `none`, some models such as Mellum2.1 may still reason internally. The gateway removes the reasoning and returns the completed answer; this does not save processing time.
- Doctor checks the built-in engine, its process and registered models.

**Tasks**

- Closing a Task no longer waits for participants' running turns. Its dedicated conversation is archived when its latest turn ends. Access replies are preserved through the ordinary close flow.
- A failed or interrupted turn notifies the conversation that created the work, including Dot. It does not notify a worker that only returned a result.

**Known limits**

- Memory estimates are approximate, particularly for hybrid models. Newly registered GGUF models default to a context of 32,768 tokens; the skill proposes a fitting context before loading.
- Cut-turn notices are sent immediately, even when the recipient's quota is exhausted. If the first Access delivery process dies before recording acceptance and the Task closes at the same moment, its automatic reply may be lost. A cloud conversation outside Dot may have its notice routed to Dot when the link is active and the local catalogue is readable.
- The installed-version verification of a real Ollama model after recovery and a real oMLX key remains pending. R283 did not include the panel, Loyal requantization or Jobs inside an already open conversation.

### R284 · ZeroSpace Panel for Mac

Open `~/Applications/ZeroSpace Panel.app` or run `"$HOME/Library/Application Support/ZeroSpace/bin/zerospace" panel` in Terminal. The installer includes the signed app. No separate build is needed.

- The home view shows savings, hours and the hourly rate for the selected period. Explore Tasks, Routines, To-dos, Users and licenses, Models and Memory from the same window.
- The panel receives live updates from ZeroSpace Data while the window is open. It preserves filters and expanded rows as records change and reconnects after an interruption.
- If the panel is moved or removed, other ZeroSpace services can still start. Reinstalling the same release can restore a missing panel without replacing an unrelated app at its destination.

### R296 · Shared Intelligence, quota readings and verified turns

- Intelligence now follows one policy for OpenAI, Claude and Gemini models. The effort you choose in the selector is the minimum for work. ZeroSpace can raise it for demanding steps and return to your minimum. Exact assignments stay fixed.
- Claude can change effort between tool calls within a turn. ZeroSpace sends each change once and Status shows it as pending until a later Claude reply confirms it.
- Each conversation receives the effort levels of its selected model from the first turn. Opening a Task conversation checks that the chosen model and level are available.
- OpenAI quota readings no longer stop at five seconds when macOS takes longer to verify the Codex app. Repeated readings reuse that verification while Codex stays unchanged, which lowers background work.
- When a scheduled routine continues after your answer, Verify returns the turn that contains it, so the routine can record the correct entry. If the match is unclear, the turn stays empty.

**Known limits**

- Gemini can change effort only between safe requests. A change in the middle of a turn may have to wait for the next one.
- These changes were tested in isolated environments. Checks with live Claude, Gemini and Codex sessions are still pending.

### R295 · Panel updates, license checks and suspended licenses

- Updates no longer stop when another process, such as Spotlight, is only reading the Panel. The Panel also reopens normally in that case.
- Background automations check the license at most once per second while they wait for or receive an answer from the Relay. This lowers background activity on the Mac.
- With a suspended license you can still close, document and annotate existing Tasks, finish open routine records, edit, pause or delete scheduled routines, and rename users. Creating Tasks, routines and users still requires an active license, and existing work waits for reactivation.

### R294 · Routine execution, status checks and quota reporting

- Simulator keeps follow-up messages on the same Relay connection and reports a pending command when its turn ends. Routine instructions keep the revision in the start and finish examples aligned with the active guide.
- The Panel tracks Mac permissions separately during a refresh. A permission that needs a new check stays unverified until its result arrives.
- Task records the observation time for each provider. A late report of an older Gemini balance no longer replaces a newer reading.
- The model gateway uses interactive scheduling on macOS. Status checks reuse unchanged information when it is safe to do so.
- Onboarding explains how to send a requested contact card to the confirmed destination.
- The installer keeps its window open when the main button is disabled, including before language selection and while an update starts.

### R293 · Panel updates, permissions and model selection

- Doctor can check the running Panel version, close the window and restart the Panel. Updates wait for a confirmed exit and verify the replacement when reopening a previously open Panel.
- The Panel separates six Mac permissions from Messages access. Denied permissions have their own count, and service failures remain visible.
- Task Status and Routing use the model IDs and reasoning levels available when opening a conversation. Copilot Auto leaves reasoning to the provider.
- OpenAI quota readings recover each window independently. Gemini weekly usage is shared across Data and Intelligence. Task coordinates refreshes with other readers.
- You can change Zero’s name and icon independently. Guided setup helps you choose an iMessage address and review the contact and its photo.
- Routine replies stay with the Relay that submitted the request. Status checks can continue when a Codex server is slow to respond.

### R292 · Licenses and ZeroSpace Panel

- ZeroSpace verifies licenses with a separately signed executable. Future license-only updates can keep the permissions app unchanged. The preproduction build does not enable live purchases.
- The panel shows access dates, perpetual licenses and unlimited collaborator plans. It also reports payment issues while access is still active.
- User administration and the status view have been updated. The model gateway and WhatsApp use the same license verifier.

### R291 · Persistent Mode, GitHub Copilot and shared quotas

- Task can open a new conversation in native Persistent Mode on supported models. The first turn inherits the selection. Intelligence reports selection and execution separately.
- A signed-in GitHub Copilot CLI can run a ZeroSpace worker with the usual instructions, context and tools. Auto lets Copilot choose the model and reasoning level. Intelligence shows the reported model, effort and token counts, including cache use when available.
- Home, Data and Intelligence now share GitHub Copilot plan and quota information alongside OpenAI, Claude and Gemini. Account limits keep their own units and renewal dates.
- During a conversation, the next turn can use the latest available Copilot or Claude reading while a refresh is still running. A partial update preserves other valid limits for the same account and plan.

### R290 · Task hours, conversation archiving and model settings

- Task records each contributor’s hours, distinguishes a declared zero from a missing entry and counts completed routines once. Zero can record supervision across Tasks.
- Closing a Task schedules dedicated worker conversations for archiving. Shared conversations can stay visible.
- ZeroSpace preserves native model settings, including Persistent where available. Status distinguishes the selection from confirmed execution.
- Conversations receive shared quota readings at the start of each turn. Slow refreshes run in the background. Manual Status requests a fresh reading.

### R289 · Intelligence and shared quotas

- Intelligence uses native Gemini effort controls when available and respects explicit selections.
- New preferences and quota changes are added to new input when the conversation history can be preserved.
- Home and Intelligence share recent OpenAI and Claude quota readings, even with the panel closed. Status requests a background refresh. Gemini quotas require a live reading.
- Home keeps valid readings during a gateway restart and removes them when the account changes or the readings expire.

### R288 · Panel histories, Memory and Home

- Open task histories and participant logs at the latest section. Move between sections, jump to either end or select the original in Finder. Task histories wrap long lines.
- Memory keeps results visible while new content is indexed. Editing or removing a source clears outdated matches.
- Home follows local Codex activity to refresh quota readings and fits the initial window to the available display area.

### R287 · Managed MLX updates

- MLX now runs the server shipped with ZeroSpace. Compatible MLX dependencies from R285 and R286 stay in place.
- Long prompts and reasoning can take time before any text appears. The server keeps the connection open and checks for cancellation between batches and tokens. A batch already running may take time to finish.
- Task gives separate context guidance for conversations and short Jobs. Check the model’s maximum window and available memory before increasing the context.
- Concurrent model selection and measurement preserve each other’s changes. If you registered an MLX model before this update, register the same folder again before unmounting its volume to refresh the file identity.

### R286 · Panel languages, quotas and Claude

- Choose English, Spanish, French, German, Italian or Portuguese in the Mac panel. Your choice is saved.
- Home shows the remaining account quota for Codex, Claude and Gemini when a provider reports a current reading. Disabled or missing providers keep an empty card.
- Claude Intelligence is on by default in Task conversations. It reports the requested effort, the level passed to Claude Code and the latest confirmed effort. Explicit settings still take precedence.
- Claude receives changed preferences without rewriting the cached prefix, including after the gateway restarts while a tool is pending.

Quota readings may be temporarily unavailable while the account is being checked. Claude account windows do not show a separate Opus allowance.

### R285 · Local models, Tasks and Memory

- Run local MLX text models on Apple Silicon with MLX-LM. Setup is optional. GGUF and MLX models share one active slot. Check memory estimates before loading and preview which GGUF files would be removed before deleting weights.
- The Mac panel tracks work by assignment, including when a conversation handles several Tasks. It refreshes Task activity, pending items and totals together.
- Memory preserves source citations across history updates and handles edits and interrupted imports more reliably.
- Task keeps pending capture and hours records separate so the previous release can still read its files. The installer improves recovery after interrupted updates.

You can give Zero a name and an optional emoji, or restore 🌑 Zero.

If your Dot link predates the cloud relay, pair again. Existing cloud links remain active. Updating the onboarding text does not rewrite an existing Dot automation. Only forward requests the user has authorized. The new automation trusts original requests from ZeroSpace conversations for the specific action requested.

To update from R292, R293, R294 or R295, run the same installation commands. The launcher asks Doctor to schedule the update and keeps the existing permissions app. If the older Panel cannot close automatically, quit it normally and retry after checking the update receipt. Older installations that still use the integrated license host need a separate permissions app migration. Check the update receipt with the following command.

```sh
"$HOME/Library/Application Support/ZeroSpace/bin/zerospace" doctor update --json
```

Keep the extracted release folder in Downloads until installation or recovery finishes. [Downloads, component versions and checksums](downloads/README.md).
