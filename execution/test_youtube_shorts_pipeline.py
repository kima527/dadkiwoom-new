# -*- coding: utf-8 -*-
"""
유튜브 쇼츠 자동화 파이프라인 단위 · 통합 테스트.
  - shorts_receipt_builder
  - render_trade_receipt_shorts (--no-tts + ffprobe 검증)
  - upload_youtube_shorts (client_secret 탐지, non-interactive exit=2, 리트라이, 멱등성)
  - run_shorts_pipeline (모킹 E2E, 휴장일 스킵, 시크릿 마스킹)
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from execution.render_trade_receipt_shorts import (
    DarkQuantVisualEngine,
    _align_clauses_to_beat,
    _trim_silence_pcm,
    render_trade_receipt_shorts,
)
from execution.run_shorts_pipeline import (
    _redact_secrets,
    is_krx_trading_day,
    run_shorts_pipeline,
    verify_mp4_with_ffprobe,
)
from execution.shorts_receipt_builder import (
    build_shorts_receipt,
    normalize_float_tts,
    normalize_signal_time_tts,
    normalize_ticker_tts,
    normalize_time_tts,
)
from execution.upload_youtube_shorts import (
    EXIT_AUTH_REQUIRED,
    EXIT_OK,
    AuthRequiredError,
    discover_client_secret,
    main as upload_main,
    sanitize_metadata,
    upload_youtube_shorts,
)


def _write_sample_bars_jsonl(path: str, n: int = 30) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fp:
        base_px = 19100.0
        for i in range(n):
            mm = 45 + (i // 2)
            hh = 9 + (mm // 60)
            mm = mm % 60
            ss = (i % 2) * 30 + 10
            close = base_px + (i * 80.0 if i < 24 else (24 * 80.0 - (i - 23) * 90.0))
            rec = {
                "record_type": "120t_bar",
                "time": f"{hh:02d}:{mm:02d}:{ss:02d}",
                "open": close - 20.0,
                "high": close + 40.0,
                "low": close - 40.0,
                "close": close,
                "volume": 5000.0 + i * 200.0,
                "sma10": close - 30.0 if i < 22 else close + 40.0,
                "sma60": close - 80.0 if i < 23 else close - 10.0,
            }
            fp.write(json.dumps(rec, ensure_ascii=False) + "\n")


class TestShortsReceiptBuilder(unittest.TestCase):
    def test_tts_normalizations(self) -> None:
        self.assertEqual(normalize_ticker_tts("카페24"), "카페 이십사")
        self.assertIn("아홉 시 오십 분", normalize_time_tts("09:50:44"))
        self.assertEqual(normalize_float_tts(9.12, 2), "구점일이")
        self.assertEqual(normalize_signal_time_tts("오전 9시 50분"), "오전 아홉 시 오십 분")
        self.assertLessEqual(DarkQuantVisualEngine.SUB_Y1, 1300)

    def test_override_receipt_showcase_and_chart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tick_dir = os.path.join(tmp, "tick")
            log_dir = os.path.join(tmp, "logs")
            os.makedirs(log_dir, exist_ok=True)
            _write_sample_bars_jsonl(os.path.join(tick_dir, "20261208", "042000_120t.jsonl"), n=36)
            ov_path = os.path.join(tmp, "ov.json")
            with open(ov_path, "w", encoding="utf-8") as fp:
                json.dump({
                    "trade_receipt": {
                        "mode": "DRY_RUN",
                        "ticker_name": "카페24",
                        "ticker_code": "042000",
                        "buy_time": "09:50:44",
                        "buy_price": 19290,
                        "sell_time": "10:02:10",
                        "sell_price": 21050,
                        "hold_duration": "11분 26초",
                        "return_pct": 9.12,
                        "sell_reason": "SMA10_60_DC",
                    },
                    "funnel": {"universe_count": 2000, "candidate_count": 17, "rvp_pct": 158, "acc3_count": 35},
                }, fp, ensure_ascii=False)
            out_p = os.path.join(tmp, "out.json")
            res = build_shorts_receipt(
                target_date="20261208",
                receipt_json=ov_path,
                state_path=os.path.join(tmp, "missing_state.json"),
                log_dir=log_dir,
                tick_cache_dir=tick_dir,
                out_path=out_p,
            )
            self.assertEqual(res["scenario"], "REPLAY_PATCH_SHOWCASE")
            self.assertEqual([b["id"] for b in res["beats"]], ["B1", "B2", "B3", "B4", "B5"])
            self.assertGreater(len(res["chart_series"]["bars"]), 10)
            self.assertIn("#Shorts", res["youtube"]["title"])
            self.assertLessEqual(len(res["youtube"]["title"]), 100)
            self.assertIn("아홉 시 오십 분", res["beats"][1]["tts_text"])

    def test_daily_auto_defensive_zero_trade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tick_dir = os.path.join(tmp, "tick")
            log_dir = os.path.join(tmp, "logs")
            state_p = os.path.join(tmp, "state.json")
            os.makedirs(log_dir, exist_ok=True)
            _write_sample_bars_jsonl(os.path.join(tick_dir, "20261209", "042000_120t.jsonl"), n=20)
            with open(state_p, "w", encoding="utf-8") as fp:
                json.dump({"date": "20261209", "trades_today": 0, "daily_realized_won": 0.0}, fp)
            with open(os.path.join(log_dir, "scalp_120t_20261209.log"), "w", encoding="utf-8") as fp:
                fp.write("2026-12-09 09:05:00 MARKET_INDEX_BLOCK: 코스닥 -2%\n")
                fp.write("2026-12-09 09:10:00 OVERHEAT_BLOCK: PASS\n")
            res = build_shorts_receipt(
                target_date="20261209",
                state_path=state_p,
                log_dir=log_dir,
                tick_cache_dir=tick_dir,
                out_path=os.path.join(tmp, "def.json"),
            )
            self.assertEqual(res["scenario"], "DEFENSIVE_NO_TRADE")
            self.assertEqual(res["funnel"]["market_index_blocks"], 1)
            self.assertEqual(res["funnel"]["overheat_blocks"], 1)


class TestRenderTradeReceiptShorts(unittest.TestCase):
    def test_audio_helpers_and_render_no_tts(self) -> None:
        import numpy as np

        pcm = np.zeros(48000, dtype=np.float32)
        pcm[12000:36000] = 0.25
        trimmed, head_s = _trim_silence_pcm(pcm, thresh_db=-45.0, head_pad_ms=60.0, tail_pad_ms=80.0)
        self.assertGreater(head_s, 0.15)
        self.assertLess(len(trimmed), len(pcm))

        clauses = [
            {"display": "첫째 문장", "highlight": "첫째", "tts_words": 2},
            {"display": "둘째 문장", "highlight": "둘째", "tts_words": 2},
        ]
        aligned = _align_clauses_to_beat(clauses, [], trimmed, 0.0, len(trimmed) / 48000.0)
        self.assertEqual(len(aligned), 2)
        self.assertLess(aligned[0]["end"], aligned[1]["end"])

        with tempfile.TemporaryDirectory() as tmp:
            tick_dir = os.path.join(tmp, "tick")
            log_dir = os.path.join(tmp, "logs")
            os.makedirs(log_dir, exist_ok=True)
            _write_sample_bars_jsonl(os.path.join(tick_dir, "20261208", "042000_120t.jsonl"), n=24)
            ov = {
                "trade_receipt": {
                    "mode": "DRY_RUN", "ticker_name": "카페24", "ticker_code": "042000",
                    "buy_time": "09:50:44", "buy_price": 19290,
                    "sell_time": "10:02:10", "sell_price": 21050,
                    "hold_duration": "11분 26초", "return_pct": 9.12, "sell_reason": "SMA10_60_DC",
                }
            }
            ov_p = os.path.join(tmp, "ov.json")
            with open(ov_p, "w", encoding="utf-8") as fp:
                json.dump(ov, fp)
            rec_p = os.path.join(tmp, "rec.json")
            build_shorts_receipt(
                target_date="20261208", receipt_json=ov_p,
                state_path=os.path.join(tmp, "none.json"), log_dir=log_dir,
                tick_cache_dir=tick_dir, out_path=rec_p,
            )
            out_mp4 = os.path.join(tmp, "out.mp4")
            kf_dir = os.path.join(tmp, "kf")
            res = render_trade_receipt_shorts(
                receipt_path=rec_p, out_mp4=out_mp4,
                work_dir=os.path.join(tmp, "w"), fps=4, no_tts=True,
                keyframes_dir=kf_dir, write_metadata=False,
            )
            self.assertTrue(os.path.isfile(out_mp4))
            probe = verify_mp4_with_ffprobe(out_mp4)
            self.assertEqual((probe["width"], probe["height"]), (1080, 1920))
            self.assertEqual(probe["pix_fmt"], "yuv420p")
            self.assertGreater(probe["duration"], 20.0)
            self.assertEqual(len(res["keyframes"]), 5)


class TestUploadYouTubeShorts(unittest.TestCase):
    def test_sanitize_metadata_and_client_secret_validation(self) -> None:
        t, d, tags, cat, lang, _ = sanitize_metadata({"title": "테스트 제목", "tags": ["a", "b"]})
        self.assertIn("#Shorts", t)
        self.assertEqual(cat, "28")
        self.assertEqual(lang, "ko")

        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "client_secret_bad.json")
            good = os.path.join(tmp, "client_secret_good.json")
            with open(bad, "w", encoding="utf-8") as fp:
                json.dump({"foo": "bar"}, fp)
            with open(good, "w", encoding="utf-8") as fp:
                json.dump({"installed": {"client_id": "abc", "token_uri": "https://oauth2.googleapis.com/token"}}, fp)
            self.assertIsNone(discover_client_secret(bad))
            self.assertEqual(discover_client_secret(good), os.path.abspath(good))

    def test_non_interactive_missing_token_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            v_p = os.path.join(tmp, "v.mp4")
            m_p = os.path.join(tmp, "m.json")
            with open(v_p, "wb") as fp:
                fp.write(b"fake_mp4_bytes")
            with open(m_p, "w", encoding="utf-8") as fp:
                json.dump({"video_path": v_p, "title": "테스트 #Shorts"}, fp)
            rc = upload_main([
                "--meta", m_p,
                "--token", os.path.join(tmp, "missing_token.json"),
                "--non-interactive",
            ])
            self.assertEqual(rc, EXIT_AUTH_REQUIRED)

    def test_mocked_upload_retry_idempotency_and_comment(self) -> None:
        from googleapiclient.errors import HttpError

        with tempfile.TemporaryDirectory() as tmp:
            v_p = os.path.join(tmp, "v.mp4")
            m_p = os.path.join(tmp, "m.json")
            last_p = os.path.join(tmp, "last.json")
            with open(v_p, "wb") as fp:
                fp.write(b"0" * 1024)
            with open(m_p, "w", encoding="utf-8") as fp:
                json.dump({"video_path": v_p, "title": "카페24 #Shorts", "pinned_comment": "투명성 안내"}, fp)

            mock_resp_503 = MagicMock()
            mock_resp_503.status = 503
            err_503 = HttpError(mock_resp_503, b"Service Unavailable")

            mock_req = MagicMock()
            mock_req.next_chunk.side_effect = [err_503, (None, {"id": "vid_12345"})]
            mock_comment_req = MagicMock()
            mock_comment_req.execute.return_value = {"id": "cmt_999"}

            mock_yt = MagicMock()
            mock_yt.videos.return_value.insert.return_value = mock_req
            mock_yt.commentThreads.return_value.insert.return_value = mock_comment_req

            with patch("execution.upload_youtube_shorts.time.sleep", return_value=None):
                r1 = upload_youtube_shorts(
                    meta_path=m_p, last_upload_path=last_p,
                    post_comment=True, youtube_service=mock_yt,
                )
            self.assertEqual(r1["status"], "UPLOADED")
            self.assertEqual(r1["video_id"], "vid_12345")
            self.assertEqual(r1["comment_id"], "cmt_999")

            # 동일 파일 재실행 시 SHA-256 멱등성 스킵
            r2 = upload_youtube_shorts(
                meta_path=m_p, last_upload_path=last_p, youtube_service=mock_yt,
            )
            self.assertEqual(r2["status"], "SKIPPED_DUPLICATE")
            self.assertEqual(mock_yt.videos.return_value.insert.call_count, 1)

            # 기존 비공개 영상 public 전환 + 댓글 게시 확인
            mock_yt.videos.return_value.update.return_value.execute.return_value = {"id": "vid_12345", "status": {"privacyStatus": "public"}}
            with patch("execution.upload_youtube_shorts.time.sleep", return_value=None):
                r3 = upload_youtube_shorts(
                    meta_path=m_p, last_upload_path=last_p,
                    publish_video_id="vid_12345", auto_public=True, youtube_service=mock_yt,
                )
            self.assertEqual(r3["status"], "PUBLISHED_UPDATED")
            self.assertEqual(r3["privacy"], "public")
            self.assertEqual(r3["comment_id"], "cmt_999")


class TestRunShortsPipeline(unittest.TestCase):
    def test_redaction_and_holiday_guard(self) -> None:
        self.assertNotIn("SECRET_XYZ", _redact_secrets("https://api.telegram.org/bot123456:SECRET_XYZ_0000000000000000/sendMessage"))
        self.assertFalse(is_krx_trading_day("20261206"))  # Sunday
        self.assertFalse(is_krx_trading_day("20261225"))  # Christmas

    def test_e2e_mocked_pipeline_and_auth_required(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mock_req = MagicMock()
            mock_req.next_chunk.return_value = (None, {"id": "yt_pipe_01"})
            mock_yt = MagicMock()
            mock_yt.videos.return_value.insert.return_value = mock_req
            mock_yt.commentThreads.return_value.insert.return_value.execute.return_value = {"id": "c1"}

            out_mp4 = os.path.join(tmp, "pipe.mp4")
            with patch("execution.upload_youtube_shorts.time.sleep", return_value=None):
                rc, res = run_shorts_pipeline(
                    target_date="20261208",
                    receipt_json=os.path.join(PROJECT_ROOT, ".tmp", "cafe24_20261208_receipt.json"),
                    out_mp4=out_mp4,
                    fps=4,
                    no_tts=True,
                    dry_run_upload=False,
                    post_comment=True,
                    lock_path=os.path.join(tmp, "pipe.lock"),
                    youtube_service=mock_yt,
                    tmp_dir=tmp,
                    work_dir=os.path.join(tmp, "w1"),
                    last_upload_path=os.path.join(tmp, "last.json"),
                )
            self.assertEqual(rc, EXIT_OK)
            self.assertEqual(res["upload"]["video_id"], "yt_pipe_01")

            # 인증 누락 non-interactive 시 exit=2 반환 확인
            rc2, res2 = run_shorts_pipeline(
                target_date="20261208",
                receipt_json=os.path.join(PROJECT_ROOT, ".tmp", "cafe24_20261208_receipt.json"),
                out_mp4=os.path.join(tmp, "pipe2.mp4"),
                fps=4,
                no_tts=True,
                non_interactive=True,
                lock_path=os.path.join(tmp, "pipe2.lock"),
                token_path=os.path.join(tmp, "no_such_token.json"),
                tmp_dir=tmp,
                work_dir=os.path.join(tmp, "w2"),
                last_upload_path=os.path.join(tmp, "last2.json"),
            )
            self.assertEqual(rc2, EXIT_AUTH_REQUIRED)
            self.assertEqual(res2["status"], "AUTH_REQUIRED")

    def test_tomorrow_surge_shorts_e2e_no_tts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            picks_p = os.path.join(tmp, "tomorrow_surge_picks_20261214.json")
            with open(picks_p, "w", encoding="utf-8") as fp:
                json.dump({
                    "as_of_date": "20261214",
                    "evaluated_count": 213,
                    "stage1_codes": 197,
                    "cond_log_codes": 105,
                    "top_picks": [
                        {
                            "code": "121600", "name": "나노신소재", "surge_score": 71.4,
                            "overheat_warning": False, "close": 82700, "day_ret_pct": 14.07,
                            "tv_eok": 338.7, "tv_ratio": 3.4, "supply_mult": 3.2,
                            "gijun": 73500, "seryek": 74020, "gate_high": 84300,
                            "ref_stop_2_5pct": 80600, "d5_tier": "C_PARTIAL",
                            "cond_hits": 1, "max_rvp": 0.0,
                            "reasons": ["기준선&세력선 당일첫돌파", "일봉수급폭발", "테마(AMOLED_소재)"],
                        },
                        {
                            "code": "236200", "name": "슈프리마", "surge_score": 70.0,
                            "overheat_warning": False, "close": 70000, "day_ret_pct": 9.03,
                            "tv_eok": 89.6, "tv_ratio": 1.3, "supply_mult": 3.1,
                            "gijun": 64600, "seryek": 65720, "gate_high": 54100,
                            "ref_stop_2_5pct": 68200, "d5_tier": "S_TRIPLE_BREAK",
                            "cond_hits": 1, "max_rvp": 1014.0,
                            "reasons": ["일봉5대선 S_TRIPLE", "Top1대장주(9회)"],
                        },
                        {
                            "code": "041460", "name": "한국전자인증", "surge_score": 63.0,
                            "overheat_warning": True, "close": 6150, "day_ret_pct": 29.47,
                            "tv_eok": 1909.9, "tv_ratio": 2.3, "supply_mult": 2.7,
                            "gijun": 5250, "seryek": 3750, "gate_high": 3090,
                            "ref_stop_2_5pct": 5990, "d5_tier": "S_TRIPLE_BREAK",
                            "cond_hits": 1, "max_rvp": 0.0,
                            "reasons": ["일봉5대선 S_TRIPLE", "당일급등연속(+29.5%)"],
                        },
                    ],
                }, fp, ensure_ascii=False)

            fake_chart = {
                "code": "121600",
                "bars": [
                    {"time": f"12/{i+1:02d}", "open": 70000 + i * 500, "high": 71000 + i * 600, "low": 69500 + i * 400, "close": 70500 + i * 550, "volume": 10000, "sma10": 70200 + i * 450, "sma60": 73500}
                    for i in range(20)
                ],
                "entry_bar_idx": 14,
                "exit_bar_idx": 19,
                "peak_bar_idx": 19,
                "peak_price": 83000.0,
                "total_0b_ticks": 0,
                "total_0d": 0,
                "max_gangdo": 0.0,
            }

            mock_req = MagicMock()
            mock_req.next_chunk.return_value = (None, {"id": "yt_surge_01"})
            mock_yt = MagicMock()
            mock_yt.videos.return_value.insert.return_value = mock_req
            mock_yt.commentThreads.return_value.insert.return_value.execute.return_value = {"id": "c_surge"}

            with patch("execution.shorts_receipt_builder._load_daily_chart_for_surge", return_value=fake_chart), \
                 patch("execution.upload_youtube_shorts.time.sleep", return_value=None):
                rc, res = run_shorts_pipeline(
                    target_date="20261214",
                    source="tomorrow-surge",
                    picks_json=picks_p,
                    fps=4,
                    no_tts=True,
                    post_comment=True,
                    lock_path=os.path.join(tmp, "surge.lock"),
                    youtube_service=mock_yt,
                    tmp_dir=tmp,
                    work_dir=os.path.join(tmp, "ws"),
                    last_upload_path=os.path.join(tmp, "last_surge.json"),
                )
            self.assertEqual(rc, EXIT_OK)
            self.assertEqual(res["receipt"]["scenario"], "TOMORROW_SURGE_PICKS")
            self.assertEqual(res["receipt"]["trade_receipt"]["ticker_name"], "나노신소재")
            self.assertEqual(res["upload"]["video_id"], "yt_surge_01")
            self.assertIn("내일(", res["receipt"]["youtube"]["title"])
            self.assertIn("한국전자인증", res["receipt"]["youtube"]["pinned_comment"])


if __name__ == "__main__":
    unittest.main()
