# SOP: 120틱 단타 봇 매매 영수증 유튜브 쇼츠 자동 제작 및 업로드

## 1. 목적 및 3계층 구조
- **Layer 1 (Directive)**: `directives/youtube_shorts_automation.md` (본 문서)
- **Layer 2 (Orchestration)**: `execution/run_shorts_pipeline.py` (`build -> render -> ffprobe 검증 -> YouTube 업로드 -> Telegram 전송`)
- **Layer 3 (Execution)**:
  - `execution/shorts_receipt_builder.py`: 일일 봇 상태·거래 JSONL·로그·틱 캐시(또는 명시적 `--receipt-json`)에서 5-Beat 쇼츠 데이터셋과 실거래 차트 시계열 추출
  - `execution/render_trade_receipt_shorts.py`: Korean Edge-TTS(`ko-KR-InJoonNeural`) + 순수 NumPy UI SFX + 2-Pass `loudnorm`(-14 LUFS) + `1080x1920` 프레임별 애니메이션 MP4 렌더링
  - `execution/upload_youtube_shorts.py`: OAuth 2.0 Resumable Upload (`youtube.upload`, `youtube.force-ssl` 스코프 및 투명성 고정 댓글 자동 게시)

---

## 2. 표준 입력 및 산출물 경로
- **입력(자동 모드)**:
  - `execution/scalp_120t_state.json` (`date == YYYYMMDD`일 때만 당일 거래로 인정)
  - `logs/scalp_120t_{YYYYMMDD}.jsonl` (`BUY` / `SELL_PARTIAL` / `SELL` 이벤트 페어링)
  - `logs/scalp_120t_{YYYYMMDD}.log` (조건검색·호가가드·지수차단·과열차단 깔때기 집계)
  - `.tmp/tick_cache/{YYYYMMDD}/{code}_120t.jsonl` (`120t_bar` 및 `0B`/`0D` 틱)
- **중간/최종 산출물**:
  - `.tmp/trade_receipt_{YYYYMMDD}.json` & `.tmp/trade_receipt_latest.json`
  - `.tmp/trade_receipt_shorts_{YYYYMMDD}.mp4` (및 `D:\DailyQuant\Trade_Receipt_Shorts_{YYYYMMDD}.mp4` 복사본 저장 가능)
  - `.tmp/sns_metadata_today.json` & `.tmp/shorts_work_{YYYYMMDD}/keyframe_*.png`
  - `.tmp/last_uploaded_youtube.json` (중복 업로드 방지용 `date` + `video_sha256` 캐시)

---

## 3. 유튜브 쇼츠 세이프존 및 오디오-비주얼 규격
- **캔버스**: `1080x1920` (9:16), `libx264` (`yuv420p`, `+faststart`, `aac 192k`)
- **UI 침범 금지 세이프존**:
  - 상단 노치/상태바 여유: `y >= 120` (상단 HUD `y: 120..210`)
  - 우측 좋아요/댓글/공유 컬럼 회피: `y >= 750` 구간 핵심 버튼·차트·카드 중심 배치 시 우측 여백 확보 (`x <= 912`)
  - 하단 제목/채널/구독 오버레이 회피: **모든 자막·영수증·CTA 화살표 하단 `y <= 1295` 엄수** (`y: 1140..1295` 자막 밴드, 하단 `y >= 1310` 약 32% 비움)
- **오디오 마스터링**:
  - Beat 1~5 개별 TTS 생성 후 무음 트림(`-45 dBFS`) + WSOLA `atempo` (`[0.92, 1.20]`) 적응 보정 → `timeline.json` 기반 비주얼 100% 락
  - UI/체결/패치 효과음 `-18 dB` 믹싱 후 FFmpeg 2-Pass `loudnorm(I=-14, TP=-1.5, LRA=7)` 적용

---

## 4. YouTube OAuth 2.0 최초 1회 인증 및 무인 자동화 유의사항
1. **클라이언트 시크릿 자동 탐색 순서**:
   `--client-secret` → `YOUTUBE_CLIENT_SECRET_PATH` 환경변수 → 워크스페이스 `client_secret*.json` → `~/Downloads/client_secret_*.json`
2. **최초 1회 대화형 인증** (`token_youtube.json` 미존재 시):
   ```powershell
   .\.venv\Scripts\python.exe execution\upload_youtube_shorts.py --authenticate
   ```
   - `token_youtube.json`과 `client_secret*.json`은 `.gitignore`에 의해 커밋 대상에서 자동 제외됩니다.
3. **7일 만료 주의 (GCP OAuth 동의 화면 Testing 모드)**:
   - GCP 프로젝트가 `Testing` 상태이면 Refresh Token이 7일마다 만료(`invalid_grant`)될 수 있습니다. 무인 장기간 자동화를 위해서는 Google Cloud Console에서 앱을 `Production`으로 게시하거나 주 1회 `--authenticate`를 갱신해야 합니다.
4. **무인 실행(`--non-interactive` / 작업 스케줄러)**:
   - 인증 토큰이 없거나 만료된 경우 브라우저를 띄워 블로킹하지 않고 **종료 코드 `2` (`AUTH_REQUIRED`)**를 반환하며, 텔레그램(설정 시)으로 완성된 MP4 영상과 1줄 인증 안내를 함께 발송합니다.

---

## 5. 일일 자동 실행 (Windows 작업 스케줄러 권장)
- `Scalp120t_YouTube_Shorts_Daily`: 평일(월~금) **`16:00`** 실행
  - `scalp_120t_bot.py` (`15:25` 종료)와 `daily_5lines_bot.py --mode plan` (`15:40`) 완료 후 실행되므로 키움 REST 충돌이 없습니다.
  - 기본 공개 설정: `--privacy public` (및 `--auto-public`, 투명성 고정 댓글 `commentThreads.insert` 자동 게시 + 전파 지연 재시도 기본 활성; 필요 시 `--privacy unlisted` / `--no-post-comment` / `--publish-at` 전환 가능).
