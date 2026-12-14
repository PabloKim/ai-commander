# AI커맨더 (AI Commander)

[English README](README.en.md)

AI커맨더는 내 PC에서 돌아가는 작은 대시보드와 Runner입니다. 이미 쓰고 있는 구독(Claude · ChatGPT · Gemini)의 공식 CLI를 이용해, 여러 AI 코딩 도우미가 하나의 요청을 나눠서 처리하고 서로 검증하게 합니다.

- **헤드** (GPT 또는 Claude): 요청을 읽고 하위 작업으로 나눈 뒤 결과를 합칩니다.
- **검증** (헤드가 아닌 다른 AI): 합친 결과를 따로 확인합니다.
- **하위 작업자** (Gemini, 선택적으로 무료 AI Kilo): 하위 작업을 맡습니다. 무료 AI는 공개 작업에만 씁니다.

AI커맨더는 비밀번호·토큰·API 키를 저장하지 않습니다. 각 AI는 그 회사의 공식 CLI로 호출하고, 로그인은 사용자가 CLI에서 직접 합니다. 사용자가 켜지 않으면 유료 API를 쓰지 않습니다.

## 준비물

- Python 3.10 이상, Git
- 아래 CLI 중 하나 이상 (로그인된 상태)
  - Claude Code: `npm install -g @anthropic-ai/claude-code`
  - OpenAI Codex: `npm install -g @openai/codex`
  - Google Antigravity CLI `agy`
- 선택: GitHub CLI `gh` (GitHub 저장소 연결 시), Tailscale (휴대폰·다른 PC에서 대시보드를 쓸 때)
- Windows와 Linux에서 시험했습니다. macOS는 동작할 것으로 보이지만 아직 공식 지원은 아닙니다.

## 시작하기

```bash
git clone https://github.com/<owner>/<this-repo>.git
cd <this-repo>
./ai-mem.sh          # Linux / macOS
AI-Mem.bat           # Windows
```

두 실행기에서 같은 명령을 쓸 수 있습니다.

| 명령 | 하는 일 |
|---|---|
| `check` | Python, Git, AI CLI, 작업 폴더를 점검합니다. AI를 호출하지 않습니다. |
| `probe claude\|gpt\|gemini\|kilo` | 짧은 실제 호출을 한 번 합니다(사용량 1회). |
| `dashboard` | 대시보드만 엽니다. |
| `backup`, `backups`, `restore 이름` | 설정 백업, 목록, 복원 |
| `test` | 전체 테스트 실행 |

대시보드는 기본적으로 `127.0.0.1`에서만 열립니다.

## 꼭 알아둘 점: 작업 기록은 저장소에 커밋됩니다

Runner는 요청(`tools/ai-collab/tasks/`), 결과 보고서(`tools/ai-collab/reports/`), 첨부 이미지(`tools/ai-collab/inbox/`)를 작업 저장소에 커밋하고, 실행 상태를 `runner-status` 브랜치에 계속 푸시합니다. **실제로 쓸 때는 이 저장소를 그대로 쓰지 말고, 비공개 저장소로 복제해서 그 비공개 저장소에서 실행하세요.** 공개 저장소에서 Runner를 돌리면 요청 내용과 PC 이름이 공개됩니다.

## 설정

- **AI 연결**: 대시보드의 ⚙ 설정 → 계정 연결에서 각 CLI 로그인 창을 엽니다.
- **비밀값**: API 키가 꼭 필요하면 `tools/ai-collab/secrets.local.env.example`을 `secrets.local.env`로 복사해 채웁니다. 이 파일은 Git에서 제외됩니다.
- **작업 저장소**: Runner는 이 저장소의 GitHub `origin`을 기준으로 작업을 주고받습니다. 다른 이름을 쓰려면 `AI_COMMANDER_REPO=owner/name`, `AI_COMMANDER_BRANCH=main` 환경변수를 지정합니다.
- **사설망(Tailscale) 서버 모드**: Windows에서 `AI_COMMANDER_PORT`와 `AI_COMMANDER_TAILNET_ORIGIN`(예: `https://my-pc.your-tailnet.ts.net`)을 지정하고 `AI-Mem.bat server`로 실행합니다. 원격 쓰기는 지정한 Origin, 허용 Host, 토큰이 모두 맞아야만 통과합니다.
- **규칙**: 모든 AI가 읽는 공통 지침은 [`agent.md`](agent.md), AI커맨더 규칙은 [`tools/ai-collab/RULES.md`](tools/ai-collab/RULES.md)입니다. 자신의 방식에 맞게 고쳐 쓰세요.

## 주요 기능

- **요청·결과**: 요청을 입력하고 헤드와 대상 프로젝트를 고른 뒤, 작업 모니터에서 진행을 실시간으로 봅니다.
- **프로젝트**: GitHub 저장소(기본 읽기 전용, 프로젝트별 쓰기 허용)와 GitHub 없이 쓰는 로컬 Git 프로젝트를 지원합니다.
- **탐색기**: 저장 위치와 앱은 하나씩 허용하기 전까지 막혀 있습니다.
- **원격 접속**: Tailscale 같은 사설망을 권장합니다. 6자리 기기 승인 또는 GitHub/Google 로그인을 선택할 수 있습니다.
- **MCP**: `mcp_server.py`가 Claude Desktop, Claude Code 같은 MCP 클라이언트에 읽기 전용 도구를 제공합니다.

## 안전 원칙 요약

- 승인 없이 유료 API를 쓰지 않습니다. 구독 CLI만 씁니다.
- 키와 토큰은 Git이나 로그에 남기지 않습니다.
- 무료 AI는 공개 작업의 하위 작업만 맡고, 헤드나 검증은 맡지 않습니다.
- 자동 적용은 허용 범위 안에서, 검증을 통과한 뒤에만 합니다.

## 라이선스

[MIT](LICENSE)
