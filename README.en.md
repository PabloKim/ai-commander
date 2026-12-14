# AI Commander

[한국어 README](README.md)

AI Commander is a small local dashboard and Runner. Several AI coding assistants work on one request together, using the subscriptions you already have:

- **Head** (GPT or Claude) reads the request, splits it into sub-tasks and merges the results.
- **Verifier** (the other one of GPT and Claude) checks the merged result separately.
- **Sub** (Gemini) and optional **free workers** (Kilo, public tasks only) take sub-tasks.

The two take turns: pick GPT as head and Claude verifies, or the other way round. Press the 헤드/검증 (Head/Verify) button on either chip and they swap.

AI Commander never stores passwords, tokens or API keys. Each AI is used through its vendor's official CLI, and you sign in to that CLI yourself. No paid API is added without your approval.

## Requirements

- Python 3.10 or newer, Git
- At least one of these CLIs, signed in:
  - Claude Code (`npm install -g @anthropic-ai/claude-code`)
  - OpenAI Codex (`npm install -g @openai/codex`)
  - Google Antigravity CLI `agy` (https://antigravity.google/docs/cli/install)
- Optional: GitHub CLI `gh` (only needed to connect GitHub repositories), Tailscale (only for using the dashboard from a phone or another PC)
- Tested on Windows and Linux. macOS should work but is not marked as supported yet.

## Start

```bash
git clone <this repository>
cd <repository>
./ai-mem.sh          # Linux / macOS
AI-Mem.bat           # Windows
```

Other commands, the same on both launchers:

- `check`: checks Python, Git, the AI CLIs and the workspace. It makes no AI call.
- `probe claude|gpt|gemini|kilo`: makes one short real call (uses quota once).
- `dashboard`: starts the dashboard only.
- `backup`, `backups` and `restore NAME`: back up settings, list backups, restore one.
- `test`: runs all tests.

The dashboard listens on `127.0.0.1` only.

## Important: task history is committed to the repository

The Runner commits requests (`tools/ai-collab/tasks/`), reports (`tools/ai-collab/reports/`) and attached images (`tools/ai-collab/inbox/`) to the working repository, and keeps pushing its live status to a `runner-status` branch. **Run it from a private copy of this repository, not from a public one**, or your requests and PC name become public.

Configuration: the Runner works against this checkout's GitHub `origin`. Override with `AI_COMMANDER_REPO=owner/name` and `AI_COMMANDER_BRANCH=main`. Windows server mode over a private network uses `AI_COMMANDER_PORT` and `AI_COMMANDER_TAILNET_ORIGIN` (for example `https://my-pc.your-tailnet.ts.net`) with `AI-Mem.bat server`.

## Connect your AIs

Open **⚙ Settings / Accounts → Account connections**:

- **Connect**: opens the vendor's sign-in in a new terminal window on this PC (`claude auth login`, `codex login`, or `agy`). Finish signing in there, then press **Check again**.
- **Disconnect**: signs out of that CLI (`claude auth logout`, `codex logout`). For Antigravity, type `/logout` in the window that opens.
- **Reconnect**: signs out, then opens a fresh sign-in, for example to switch accounts.
- **Test call**: makes one short real call to confirm the AI answers.

**Kilo** (free AI, public tasks only) uses the terminal Kilo CLI, not Kilo Desktop: `npm install -g @kilocode/cli`, run `kilo` and sign in with `/connect`, then from the repository folder run `python tools\ai-collab\candidates.py setup --kilo (Get-Command kilo.cmd).Source` in Windows PowerShell (Linux/macOS: `python3 tools/ai-collab/candidates.py setup --kilo "$(command -v kilo)"`) and check with `candidates.py check`. If you pass `kilo.ps1` by mistake, the `kilo.cmd` next to it is saved instead.

Connection changes are allowed only on the PC itself, not from a remote device, and each one is written to the permission history.

## Sign-in (GitHub · Google)

People can be required to sign in with a GitHub or Google account before they use the Commander. AI Commander is self-hosted, so you register your own OAuth app; nothing goes through a server of ours.

- **Not set up = unchanged**: the dashboard opens on this PC (127.0.0.1); remote devices use the private network plus optional device approval.
- When on, only accounts on the **allow list** get in (`github:username`, `google:email`). An empty list cannot be turned on. Removing an account also ends its open sessions.
- By default **this PC skips sign-in**, so a wrong setup can never lock you out. "Require sign-in on this PC too" can be turned on only after you have signed in once on this PC. If you are locked out anyway: `python3 tools/ai-collab/signin.py --off`.
- A remote device signed in with an allowed account does not need a device approval code. Remote writes still need the `--allow-tailnet-origin` origin check.
- Security: HttpOnly, SameSite=Lax session cookie (Secure over https), 14 days, stored as a hash. OAuth `state` is random, single use, 10 minutes and bound to the starting browser. Sign-out is a same-origin POST. Client secrets live only in `signin.json` in the local state folder (mode 600) or in `AIC_GITHUB_CLIENT_ID/SECRET` and `AIC_GOOGLE_CLIENT_ID/SECRET`, never on the page, in Git or in logs.

Setup (Settings → Sign-in):

1. **GitHub**: Settings → Developer settings → OAuth Apps → New OAuth App. Authorization callback URL: `http://127.0.0.1/auth/github/callback` (GitHub accepts any port for 127.0.0.1). For remote use, also add `https://<your private-network address>/auth/github/callback`.
2. **Google**: Google Cloud console → APIs & Services → Credentials → OAuth client ID. For this PC only, choose **Desktop app** (no callback to register). For remote use, choose **Web application** and register `https://<your private-network address>/auth/google/callback`. Only verified email addresses are accepted.
3. Paste the Client ID and Secret, list the allowed accounts, tick **Use sign-in**, save, then press **Try signing in**.

## Language

Settings → **Language**: 한국어 / English. The default follows your browser language. Requests, answers and file names stay exactly as written. Only the dashboard's own text is translated.

## Main features

- **Requests · results**: type a request, choose the head (GPT or Claude) and the target project, and follow the live flow in **Task monitor**.
- **Projects**: GitHub repositories (read-only by default, write per project), plus local Git projects on this PC that need no GitHub account. You can publish one to GitHub after a preview, private by default.
- **Explorer**: storage places and apps are blocked until you allow each one. AI can start an app only if you also turn on "AI start" for that app.
- **Remote access**: use a private network such as Tailscale. Optional device approval with a 6-digit code made on the PC, or sign-in with GitHub / Google.
- **MCP**: `mcp_server.py` exposes read-only tools to MCP clients such as Claude Desktop or Claude Code. The external AI gateway (off by default) offers the same tools at a secret HTTPS path.

## Safety rules (summary)

- No paid APIs without approval. Subscription CLIs only.
- Keys and tokens are never written to Git or logs.
- Free AIs get public tasks only, never head or verifier work.
- Automatic apply only within the allowed scope, and only after verification passes.

See [`tools/ai-collab/RULES.md`](tools/ai-collab/RULES.md) (Korean) for the full rules and [`agent.md`](agent.md) for the shared instructions every AI reads.
