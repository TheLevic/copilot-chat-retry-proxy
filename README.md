# copilot-chat-retry-proxy

A tiny local proxy that makes VS Code Copilot Chat **automatically retry** when a
Custom Endpoint (any OpenAI-compatible API) answers with a rate limit (`429`) or a
transient `5xx`, so you never have to click **Try Again**.

```
VS Code Copilot Chat  ──►  127.0.0.1:8765 (this proxy)  ──►  your LLM API
                              │ over budget? hold briefly
                              │ 429? wait & retry
```

- **Windows and Linux, no admin rights.** One command installs it for your user and adds the
  models to VS Code. It needs only Python 3.9+ and no pip packages.
- **Waits before a 429, not after it.** With `TOKEN_BUDGET` set, it counts tokens sent
  in the last 60s and holds a request only if it would go over. Under the budget,
  requests go straight through.
- **Honors the server's hint.** It uses `Retry-After`, or `retry_after` / `retry_after_seconds`
  in the error body, and falls back to exponential backoff otherwise.
- **Shared cooldown.** A 429 on one request pauses every in-flight request, and each one
  adds a little jitter when it resumes. Copilot's parallel requests don't all
  hit the limit again the moment the wait ends.
- **Shared TPM errors pause all models.** Assist requests no longer rotate across model IDs
  when the response identifies the shared tokens-per-minute limit.
- **Automatic fallback from native `-withtools` to Assist.** With `AUTO_ASSIST_FALLBACK=1`
  (on by default), requests use the native `-withtools` route while daily credits remain.
  When the upstream signals that the daily credit budget is exhausted, the proxy transparently
  fails that same request (and subsequent `-withtools` requests) over to the Assist
  counterpart (`gemini-4-neon`) with emulated tool calls, then automatically re-probes
  `-withtools` after `Retry-After` or `BUDGET_REPROBE_SECONDS` (15 minutes by default).
- **Emulates tool calls for Assist models.** Tool schemas and conversation history are
  added to a text prompt; completed `<tool_call>` blocks are converted back into
  OpenAI-compatible tool-call events. Independent calls (several reads or searches) can come
  back in one response as parallel tool calls, which saves a full round trip per call.
  The prompt keeps parts that change on each tool step at the end, so the long front of
  the prompt stays the same between steps. Malformed tool-call text and thought-tagged
  output are suppressed instead of appearing in chat (a malformed call is re-asked once first), prior false capability refusals are
  scrubbed from Assist history, and tool results stay attached to the original request.
  If one call in a batch can't be parsed, or names a tool that isn't available, the whole
  batch is re-asked; if that fails too, the calls that parsed run and chat says how many
  were skipped. An invented tool name is only mapped to a real one when exactly one tool
  fits and it isn't an edit or terminal tool.
- **Respects cancel.** If you stop a request in VS Code while it is paced, waiting for the
  upstream, or streaming, the upstream request is dropped within about a quarter second,
  so you don't spend tokens on an answer nobody will read.
- **Streams responses** (SSE) straight through. On both the Assist and native-tools routes,
  a stream that breaks before anything reached VS Code is retried; one that breaks later
  ends with an error instead of a cut-off answer that looks complete.
- **Retries empty answers.** A chat response that ends with no choices or no text (an empty
  answer, or an error tucked inside a `200`) is retried instead of showing up blank. Only
  the start of the response is held back, until the first choice arrives.
- **Usage log.** It writes one CSV line per chat request with token counts only and never
  prompt text.
- **Local only.** It binds to `127.0.0.1` and passes your `Authorization` header through
  unchanged. It never stores your API key.

## Setup

Works on **Windows 10/11** and **RHEL 9** (also Rocky and Alma), as your normal user. Nothing
here needs admin rights or `sudo`. You need VS Code 1.122 or later, and the
address of an OpenAI-compatible API with a key for it. The installer asks for the address the
first time and saves it. If VS Code is missing, it offers to download it for you.

### Windows

In PowerShell or Command Prompt:

```
git clone https://github.com/TheLevic/copilot-chat-retry-proxy.git
.\copilot-chat-retry-proxy\install.cmd
```

Without git: choose **Code → Download ZIP** on this page, right-click the
ZIP → **Properties → Unblock**, extract it, and double-click `install.cmd`.

The installer uses the Python 3.9+ you already have. If there is none, it downloads a private
copy from python.org and checks its hash. To use that copy even though you have Python, run
`set USE_PRIVATE_PYTHON=1` in Command Prompt first.

### RHEL 9

```sh
git clone https://github.com/TheLevic/copilot-chat-retry-proxy.git
sh copilot-chat-retry-proxy/install.sh
```

Without git:

```sh
curl -fsSL https://github.com/TheLevic/copilot-chat-retry-proxy/archive/refs/heads/main.tar.gz | tar -xz
sh copilot-chat-retry-proxy-main/install.sh
```

To install without any questions, add the address: `--upstream https://api.example.com`.

If the proxy already runs as a systemd service you set up by hand, the installer takes it over,
keeps settings you added to the unit, and saves the old unit as `.bak`.

### Add your API key in VS Code

Once per machine. Signing in to GitHub is optional.

1. Press `Ctrl+Shift+P` and run **Chat: Manage Language Models**. On a new VS Code this step
   also turns on Copilot Chat, so the models don't show up before it.
2. Click the gear on the **Copilot Retry Proxy** row, choose **Update API Key**, and paste your key.
3. Open Copilot Chat and pick **Neon Native Tools** for paid first with automatic
   fallback, or **Neon Assist + Emulated Tools (FREE)** to go straight to Assist.
   Both routes share **600,000 tokens per rolling 60 seconds** by default.

VS Code stores the key; the proxy only passes it through. The model list stays empty in
folders you haven't trusted. With a Copilot Business or Enterprise account, your organization
must allow "Bring Your Own Language Model Key in VS Code".

### Install again or update

Run the installer from the new folder after extracting a GitHub ZIP or pulling changes.
It restarts the proxy, checks that the new version is running, and keeps your
`settings.env`, saved VS Code key reference and extra models. When you move to a new
machine, add the API key in VS Code there.

| From the project folder | Windows (PowerShell) | RHEL 9 |
|---|---|---|
| Fresh install, new ZIP or after a pull | `.\install.cmd` | `sh install.sh` |
| Pull from Git and install in one step | `.\install.cmd update` | `sh install.sh update` |
| Check live routing and pacing | `.\install.cmd status` | `sh install.sh status` |

### Manage it

Run these from the folder you downloaded, or from the installed copy in the table below. On
RHEL, replace `install.cmd` with `sh install.sh`.

| Command | What it does |
|---------|--------------|
| `install.cmd restart` | Restart it, for example after editing settings. |
| `install.cmd stop` | Stop it until the next `restart`. |
| `install.cmd uninstall` | Remove it and its VS Code models. Add `--purge` to delete settings and logs too. |

`--with-vscode` also installs (or updates) VS Code; `--no-vscode` leaves VS Code alone.

| | Windows | RHEL 9 |
|---|---|---|
| Program | `%LOCALAPPDATA%\Programs\copilot-retry-proxy` | `~/.local/share/copilot-retry-proxy/app` |
| Settings | `%LOCALAPPDATA%\copilot-retry-proxy\settings.env` | `~/.config/copilot-retry-proxy/settings.env` |
| Logs | `%LOCALAPPDATA%\copilot-retry-proxy` | `~/.local/state/copilot-retry-proxy` |
| Starts with | A scheduled task at logon, for your account only. If IT blocks that, your `Run` registry key. | A systemd user service. |

On both systems the proxy restarts by itself if it crashes. It stops when you log out. On RHEL
you can keep it running with `loginctl enable-linger "$USER"`, if your machine allows that.

### Troubleshooting

- **Look at the logs first:** `proxy.log` has retries, pacing, and errors. If the proxy can't
  start at all, see `supervisor.log` (Windows) or
  `journalctl --user -u copilot-retry-proxy -n 50` (RHEL).
- **Port 8765 is taken:** set `PORT` in `settings.env`, then run the installer again so the
  VS Code models use it too.
- **"No API key is saved in VS Code":** follow
  [Add your API key](#add-your-api-key-in-vs-code). VS Code never asks for a missing key.
- **`install.cmd` is blocked, or Python won't start (Windows):** some managed PCs only allow
  programs under `Program Files`. Ask IT to install Python there or to allow the script.
- **The network needs a proxy:** set `HTTPS_PROXY=http://host:port` in `settings.env`. On
  Windows the system proxy is used if you set nothing. Automatic (PAC) proxy scripts and
  proxies that need a Windows login aren't supported.
- **"can't verify the upstream certificate":** the message says which setting to use.
  - `SSL_CERT_FILE` is for a missing root CA, such as your company's. On Windows, point it
    at a PEM file with just your organization's roots; they are added to the ones Windows
    trusts. On RHEL it replaces the system list, so build a combined file:

    ```sh
    mkdir -p ~/.local/share/copilot-retry-proxy
    # If your roots came as a .p7b bundle, convert them to PEM first:
    openssl pkcs7 -print_certs -in roots.p7b -out roots.pem
    cat /etc/pki/tls/certs/ca-bundle.crt roots.pem > ~/.local/share/copilot-retry-proxy/ca-bundle.pem
    ```

    Use the full path in `settings.env`; `~` isn't expanded there.
  - `TLS_STRICT=0` is for a CA that Python 3.13+ rejects on a technicality. Certificates are
    still verified, with the same checks as RHEL 9's Python 3.9.
- **`systemctl --user` says "Failed to connect to bus" (RHEL):** this login has no user
  systemd (for example after `su`). The installer then starts the proxy in the background, but
  it won't start by itself at your next login. Log in directly and run the installer again.

### Run it by hand

To try the proxy without installing it (Ctrl+C stops it):

```sh
UPSTREAM="https://api.example.com" python3 copilot_retry_proxy.py
```

Then add the group in [`vscode/chatLanguageModels.json`](vscode/chatLanguageModels.json) to
`~/.config/Code/User/chatLanguageModels.json` (Windows:
`%APPDATA%\Code\User\chatLanguageModels.json`).

## Switch between Assist emulation and native tools

The installer adds one **Copilot Retry Proxy** group to VS Code with an entry for each route:

| Picker entry | Route | Input context |
|--------------|-------|---------------|
| **Neon Native Tools** | Default. Sends `gemini-4-neon-withtools` natively while daily credits last; automatically fails over to `gemini-4-neon` Assist emulation when the daily credit budget runs out and re-probes periodically. | 350k |
| **Neon Native Tools Large** | Same native-with-fallback route, with the 64k output allowance. | 350k |
| **Neon Assist + Emulated Tools (FREE)** | Sends `gemini-4-neon` directly; the proxy puts tool schemas in the prompt and converts `<tool_call>` output into tool-call events. | 350k |

Choose the route from the VS Code model picker. `FORCE_FREE_ASSIST=0` with
`AUTO_ASSIST_FALLBACK=1` keeps the native model on its real `-withtools` route until
daily credits run out, then automatically falls back to `gemini-4-neon` Assist emulation
and re-probes every `BUDGET_REPROBE_SECONDS` (or sooner if `Retry-After` is shorter). Set
`FORCE_FREE_ASSIST=1` only if you want every `-withtools` request routed straight to Assist
from the start. Tool emulation stays enabled for the Assist entry either way, and Neon
never rotates to Carbon or Hydrogen on 429s. The checked-in service sets
`TOKEN_BUDGET=600000` and `RPM_BUDGET=118` 
and includes Assist traffic in the shared TPM budget.

The model IDs are examples from one provider. If your API has other models, add them to the
**Copilot Retry Proxy** group in VS Code; the installer keeps models you add.

All three entries have a 350k input limit. The model entries keep their existing output
limits, and the proxy compacts old Assist history at a 350k-token estimate.

## Settings

Put these in `settings.env` (see [Manage it](#manage-it)), one `NAME=value` per line, then run
`install.cmd restart` or `sh install.sh restart`. Updates never change that file.

| Env var        | Default | Meaning |
|----------------|---------|---------|
| `UPSTREAM`     | — | Base URL of your API, without `/v1/...` (required; the installer sets it) |
| `PORT` | `8765` | Local port. After changing it, run the installer again to update VS Code. |
| `HTTPS_PROXY`, `NO_PROXY` | — | HTTP proxy for reaching the API, and hosts that skip it. Windows' system proxy is the default there. |
| `SSL_CERT_FILE` | — | PEM file of root CAs; see [Troubleshooting](#troubleshooting). |
| `TLS_STRICT` | `1` | `0` accepts CAs that fail only Python 3.13+'s extra strict checks. |
| `TOKEN_BUDGET` | `600000` | Tokens per minute shared across all models; match your provider's limit. `0` turns token pacing off. |
| `RPM_BUDGET`  | `118`   | Requests per minute shared across POST requests; match your provider's limit. `0` turns request pacing off. |
| `PACE_FREE_MODELS` | `1` | Include Assist/free models in token pacing. |
| `FORCE_FREE_ASSIST` | `0` | Always route `-withtools` model IDs to Assist instead of the native tool model. |
| `AUTO_ASSIST_FALLBACK` | `1` | Automatically fall back from `-withtools` to Assist emulation when the daily credit budget runs out. |
| `BUDGET_REPROBE_SECONDS` | `900` | Seconds to stay in Assist fallback mode before re-probing `-withtools` (uses a shorter `Retry-After` if provided). |
| `EMULATE_ASSIST_TOOLS` | `1` | Convert tool schemas to prompt text and parse returned `<tool_call>` blocks. |
| `COMPLETION_RESERVE` | `8000` | Reserve output tokens while pacing; capped at ¼ of `TOKEN_BUDGET`. |
| `COMPACT_THRESHOLD_TOKENS` | `350000` | Estimated Assist conversation size before old history is compacted. |
| `TOOL_OUTPUT_MAX_CHARS` | `48000` | Longest single tool result kept in an Assist prompt; the middle is trimmed beyond it. |
| `OLD_TOOL_COMPACT_CHARS` | `4000` | Size older tool results are trimmed to once compaction starts. |
| `CORE_TOOLS_ONLY` | `1` | Offer Assist only the core file, search, edit, terminal, and subagent tools. |
| `READ_ONLY_TOOLS_ONLY` | `0` | Set to `1` to hide write and edit tools from Assist. |
| `COMPACT_SCHEMAS` | `1` | Shorten tool descriptions and nested schemas in the Assist prompt. |
| `MALFORMED_TOOL_RETRIES` | `1` | Times to re-ask Assist, with the parse error, when it writes a `<tool_call>` that isn't valid JSON. |
| `EMPTY_RETRIES` | `2` | Retries for empty answers that aren't rate limits (each one resends the whole prompt). |
| `USAGE_DRAIN_SECONDS` | `3` | After Assist tool calls are sent early, longest time to keep reading the upstream for real token counts; `0` turns it off. |
| `QUOTA_MODE` | `low` | `high` raises the tool-output limits and offers Assist every tool. |
| `MIN_WAIT`     | `2`     | Minimum seconds per retry wait. |
| `MAX_WAIT`     | `60`    | Maximum seconds per retry wait |
| `MAX_RETRIES`  | `8`     | Retries before the error is passed to VS Code |
| `USAGE_LOG`    | `~/.local/state/copilot-retry-proxy/usage.csv` | Usage CSV; set to an empty value to disable; rotated to `.1` at 5 MB |
| `TIMING_LOG`   | `~/.local/state/copilot-retry-proxy/timing.csv` | Per-request phase timings; set to an empty value to disable; rotated to `.1` at 5 MB |
| `LOG_FILE`     | `~/.local/state/copilot-retry-proxy/proxy.log` | Retry/pacing log (same as console); rotated to `.1` at 5 MB |

**How pacing counts tokens** — Each upstream send, including a retry or a rewritten Assist
fallback, gets its own reservation in the same rolling 60-second window. The proxy estimates
the outgoing body at one token per four bytes, counts 1,500 tokens per inline image and adds
`COMPLETION_RESERVE` for the reply. It corrects the estimate when usage arrives. If a send
fails before streaming, the proxy keeps the prompt estimate and releases the output reserve.
The provider can still return a 429 if its token count differs. A shared per-minute error
pauses both routes. Daily credit exhaustion switches Native Tools to Assist.

The checked-in systemd service explicitly sets `TOKEN_BUDGET=600000`, `RPM_BUDGET=118`,
`PACE_FREE_MODELS=1`, and `AUTO_ASSIST_FALLBACK=1`. Set your provider's own limits in
`settings.env`.
Assist tool emulation repeats the tool schema and chat history on each request, so
large multi-step conversations can still use substantial prompt tokens.

## Usage log

```
time,model,status,prompt_tokens,completion_tokens,est_tokens,retries,waited_s,total_s
2026-01-01T09:00:00,my-model,200,48211,912,51034,0,0.0,14.2
```

At 5 MB the file is renamed to `usage.csv.1` (replacing any older one) and a new
`usage.csv` starts with the header row. The commands below read both files.

Tokens per model:

```sh
cd ~/.local/state/copilot-retry-proxy
awk -F, 'FNR>1 {t[$2]+=$4+$5} END {for (m in t) print t[m], m}' $(ls usage.csv.1 2>/dev/null) usage.csv
```

Seconds spent waiting (pacing + retries):

```sh
cd ~/.local/state/copilot-retry-proxy
awk -F, 'FNR>1 {w+=$8} END {print w}' $(ls usage.csv.1 2>/dev/null) usage.csv
```

## Request timing log

`timing.csv` contains one prompt-free row per POST, with a request ID and an
`assist_lane` flag for correlation.
The original `usage.csv` format stays unchanged. The timing fields are:

| Field | Meaning |
|-------|---------|
| `transform_ms` | Local request and prompt rewrite time |
| `pacing_ms` | Time spent in the local rate-budget gate |
| `upstream_headers_ms` | Time connecting and waiting for response headers, summed across attempts |
| `first_upstream_data_ms` | Time from successful response headers to the first valid upstream chunk/event (streaming replies) |
| `first_output_ms` | Time from successful response headers until the proxy sends data to VS Code |
| `tool_tag_ms` / `tool_complete_ms` | Time from response headers until `<tool_call>` starts and its closing tag arrives |
| `stream_ms` | Time spent reading and relaying the response after headers arrive |

For tool calls, `tool_complete_ms - tool_tag_ms` estimates how long the model spent
writing the call after it began. High `pacing_ms` points to the local limiter; high
`upstream_headers_ms` points to connection or response-header delay; a large
`first_upstream_data_ms` points to delay after headers before the first upstream chunk.
The file includes route, model, status, token counts, retries, and timings, but no prompt
text or tool arguments. It rotates to `.1` at 5 MB.

## Tests

```sh
python3 -m unittest
```

The tests use only the standard library. They run the proxy against a fake upstream that
streams chosen model output, covering parallel tool calls, malformed calls, thought tags,
invented tool output, prompt prefix stability, pacing, retries, 429 cooldowns and model
rotation, and log rotation.
CI (`.github/workflows/tests.yml`) runs the suite on Python 3.9 and a current 3.x.

## License

MIT
