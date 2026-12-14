# 무료 대체 AI 공개 시험 과제 (AC-FREE-FALLBACK-20261117, FR-04)

- 모든 입력은 **공개·모의 자료**. 실제 AI-Mem 소스, 키, 사업·매매 데이터 없음.
- `tasks.json`: 과제 5건(장애 분석, 결함 탐지, 최소 패치, 테스트 생성, 한국어 요구사항 누락). `must_mention`/`must_not`은 자동 1차 채점용 정규식이고, 최종 품질 점수는 다른 상위 AI가 독립 채점(7/10 기준).
- 실행: `python tools\ai-collab\candidates.py bench --model <허용 목록 모델>` (CLI 명령이 `.ai-commander/candidates/config.json`에 확인돼 있어야 함). 결과는 `.ai-commander/candidates/bench.jsonl`.
- 같은 과제를 GPT·Claude에도 같은 조건으로 돌려 비교표를 만든다(단계 4, 대표 승인 후).
