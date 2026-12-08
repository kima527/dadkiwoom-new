# -*- coding: utf-8 -*-
"""
YouTube Shorts 공식 API(Data API v3) OAuth 인증 및 자동 업로더.

주요 기능:
  1. Downloads 폴더 및 워크스페이스에서 client_secret_*.json 자동 탐지·검증
  2. token_youtube.json 로드 및 만료 시 자동 refresh (비밀값 로깅 금지)
  3. --authenticate : 데스크톱 브라우저 OAuth 최초 1회 로그인
  4. --non-interactive : headless 스케줄러 환경에서 토큰 누락/만료 시 exit code 2 (AUTH_REQUIRED) 반환
  5. --dry-run : 영상·메타데이터·OAuth 상태 사전 점검 (실제 업로드 생략)
  6. Resumable Upload (5xx 재시도) + SHA-256 멱등성 체크 + 투명성 고정 댓글 게시

사용 예:
    python execution/upload_youtube_shorts.py --authenticate
    python execution/upload_youtube_shorts.py --meta .tmp/sns_metadata_today.json --dry-run
    python execution/upload_youtube_shorts.py --meta .tmp/sns_metadata_today.json --non-interactive --post-comment
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUTH_REQUIRED = 2

YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
]

DEFAULT_TOKEN_PATH = os.path.join(PROJECT_ROOT, "token_youtube.json")
DEFAULT_META_PATH = os.path.join(PROJECT_ROOT, ".tmp", "sns_metadata_today.json")
DEFAULT_LAST_UPLOAD_PATH = os.path.join(PROJECT_ROOT, ".tmp", "last_uploaded_youtube.json")


class AuthRequiredError(RuntimeError):
    """헤드리스 실행 중 유효한 YouTube OAuth 토큰이 없거나 재인증이 필요할 때 발생."""


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    abs_path = os.path.abspath(path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    os.replace(tmp_path, abs_path)


def _atomic_write_text(path: str, content: str) -> None:
    abs_path = os.path.abspath(path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fp:
        fp.write(content)
    os.replace(tmp_path, abs_path)


def _validate_client_secret_file(path: str) -> bool:
    if not path or not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as fp:
            data = json.load(fp)
    except Exception:
        return False
    root = data.get("installed") or data.get("web")
    return isinstance(root, dict) and bool(root.get("client_id")) and bool(root.get("token_uri"))


def discover_client_secret(explicit_path: Optional[str] = None) -> Optional[str]:
    """워크스페이스 및 Downloads에서 유효한 Google OAuth client_secret JSON 탐지."""
    if explicit_path:
        abs_exp = os.path.abspath(explicit_path)
        return abs_exp if _validate_client_secret_file(abs_exp) else None

    candidates: List[str] = []
    env_p = os.environ.get("YOUTUBE_CLIENT_SECRET_PATH", "").strip()
    if env_p:
        candidates.append(env_p)

    for pat in ("client_secret*.json", "client_secrets*.json", "credentials_youtube.json"):
        candidates.extend(sorted(glob.glob(os.path.join(PROJECT_ROOT, pat))))

    dl_dir = str(Path.home() / "Downloads")
    if os.path.isdir(dl_dir):
        for pat in ("client_secret*.json", "client_secrets*.json"):
            candidates.extend(sorted(glob.glob(os.path.join(dl_dir, pat)), reverse=True))

    seen = set()
    for c in candidates:
        abs_c = os.path.abspath(c)
        if abs_c in seen:
            continue
        seen.add(abs_c)
        if _validate_client_secret_file(abs_c):
            return abs_c
    return None


def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def load_or_refresh_credentials(
    token_path: str = DEFAULT_TOKEN_PATH,
    client_secret_path: Optional[str] = None,
    non_interactive: bool = False,
    authenticate: bool = False,
) -> Tuple[Any, str]:
    """
    OAuth 자격증명을 로드/갱신하고 (Credentials, client_secret_path_used) 반환.
    토큰이 없거나 재인증이 필요할 때 non_interactive=True면 AuthRequiredError 발생.
    """
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    resolved_secret = discover_client_secret(client_secret_path)
    creds = None

    if os.path.isfile(token_path) and not authenticate:
        try:
            creds = Credentials.from_authorized_user_file(token_path, YOUTUBE_SCOPES)
        except Exception:
            creds = None

    if creds is not None and creds.expired and getattr(creds, "refresh_token", None):
        try:
            creds.refresh(Request())
            _atomic_write_text(token_path, creds.to_json())
        except RefreshError as exc:
            if non_interactive:
                raise AuthRequiredError(
                    f"YouTube OAuth 토큰 갱신 실패({exc}). 아래 명령으로 브라우저 재인증이 필요합니다: "
                    f"python execution/upload_youtube_shorts.py --authenticate"
                ) from exc
            creds = None

    if creds is None or not getattr(creds, "valid", False):
        if non_interactive and not authenticate:
            raise AuthRequiredError(
                f"YouTube OAuth 토큰({os.path.basename(token_path)})이 없거나 만료되었습니다. "
                f"1회 브라우저 로그인 실행: .\\.venv\\Scripts\\python.exe execution\\upload_youtube_shorts.py --authenticate"
            )
        if not resolved_secret:
            raise FileNotFoundError(
                "유효한 Google OAuth client_secret_*.json 파일을 찾지 못했습니다. "
                "--client-secret 인자 또는 Downloads 폴더에 OAuth JSON을 배치하세요."
            )
        creds = _run_dualstack_oauth_flow(resolved_secret, YOUTUBE_SCOPES)
        _atomic_write_text(token_path, creds.to_json())

    return creds, resolved_secret or ""


def _run_dualstack_oauth_flow(client_secret_path: str, scopes: List[str], timeout_sec: int = 300) -> Any:
    """Windows IPv6(::1) / IPv4(127.0.0.1) localhost 충돌 없는 DualStack OAuth 브라우저 인증."""
    import socket
    import threading
    import webbrowser
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from google_auth_oauthlib.flow import InstalledAppFlow

    received: Dict[str, Optional[str]] = {"url": None}
    done_ev = threading.Event()

    class _DualStackServer(HTTPServer):
        address_family = socket.AF_INET6
        allow_reuse_address = True

        def server_bind(self) -> None:
            try:
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            except Exception:
                pass
            super().server_bind()

    class _IPv4Server(HTTPServer):
        allow_reuse_address = True

    port_holder: Dict[int, int] = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if "code=" in self.path:
                port = port_holder.get(0, 8080)
                received["url"] = f"https://localhost:{port}{self.path}"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                html = (
                    "<!DOCTYPE html><html><head><meta charset='utf-8'><title>YouTube 인증 완료</title></head>"
                    "<body style='font-family:sans-serif;text-align:center;padding:60px;background:#0f172a;color:#f8fafc;'>"
                    "<h1 style='color:#4ade80;'>YouTube 업로드 인증 완료</h1>"
                    "<p>이 창을 닫으셔도 됩니다. 쇼츠 영상 업로드가 자동으로 계속됩니다.</p>"
                    "</body></html>"
                )
                self.wfile.write(html.encode("utf-8"))
                done_ev.set()
            else:
                self.send_response(404)
                self.end_headers()

    try:
        server: HTTPServer = _DualStackServer(("::", 0), _CallbackHandler)
    except Exception:
        server = _IPv4Server(("127.0.0.1", 0), _CallbackHandler)

    port = int(server.server_address[1])
    port_holder[0] = port
    server.timeout = 0.5

    def _serve() -> None:
        while not done_ev.is_set():
            server.handle_request()

    srv_thread = threading.Thread(target=_serve, daemon=True)
    srv_thread.start()

    flow = InstalledAppFlow.from_client_secrets_file(
        client_secret_path,
        scopes=scopes,
        redirect_uri=f"http://localhost:{port}/",
    )
    auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
    print(f"Please visit this URL to authorize this application: {auth_url}", flush=True)
    try:
        webbrowser.open(auth_url)
    except Exception:
        pass

    done_ev.wait(timeout=timeout_sec)
    try:
        server.server_close()
    except Exception:
        pass

    if not received["url"]:
        raise AuthRequiredError(
            "YouTube OAuth 브라우저 콜백 대기 시간이 초과되었습니다. 다시 --authenticate를 실행해 주세요."
        )

    flow.fetch_token(authorization_response=received["url"])
    return flow.credentials


def sanitize_metadata(meta: Dict[str, Any]) -> Tuple[str, str, List[str], str, str, str]:
    title = str(meta.get("title") or "파이썬 자동매매 봇 120틱 매매 영수증 #Shorts").strip()
    if "#Shorts" not in title and "#shorts" not in title:
        title = (title[:90].rstrip() + " #Shorts").strip()
    if len(title) > 100:
        title = title[:92].rstrip() + " #Shorts"
    desc = str(meta.get("description") or "").strip()[:4800]
    tags = [str(t).strip() for t in (meta.get("tags") or []) if str(t).strip()][:25]
    cat_id = str(meta.get("categoryId") or "28")
    lang = str(meta.get("defaultLanguage") or "ko")
    pinned = str(meta.get("pinned_comment") or "").strip()
    return title, desc, tags, cat_id, lang, pinned


def _resumable_insert_with_retry(request: Any, max_retries: int = 5) -> Dict[str, Any]:
    from googleapiclient.errors import HttpError

    retry_statuses = {500, 502, 503, 504}
    response = None
    attempt = 0
    while response is None:
        try:
            _, response = request.next_chunk()
        except HttpError as exc:
            status = getattr(getattr(exc, "resp", None), "status", None)
            if status in retry_statuses and attempt < max_retries:
                attempt += 1
                time.sleep(min(32.0, float(2 ** attempt)))
                continue
            raise
        except (ConnectionError, TimeoutError, OSError):
            if attempt < max_retries:
                attempt += 1
                time.sleep(min(32.0, float(2 ** attempt)))
                continue
            raise
    return response


def _post_pinned_comment_with_retry(
    youtube_service: Any,
    video_id: str,
    comment_text: str,
    privacy_status: str,
    initial_delay_s: float = 2.5,
    max_attempts: int = 3,
) -> Tuple[Optional[str], Optional[str]]:
    """업로드 직후 공개/일부공개 영상에 투명성 고정 댓글 게시 (전파 지연/일시 오류 재시도)."""
    if not comment_text.strip():
        return None, None
    if privacy_status == "private":
        return None, "SKIPPED_COMMENT_ON_PRIVATE_VIDEO"
    if initial_delay_s > 0:
        time.sleep(initial_delay_s)
    last_err = None
    for attempt in range(max_attempts):
        try:
            c_req = youtube_service.commentThreads().insert(
                part="snippet",
                body={
                    "snippet": {
                        "videoId": video_id,
                        "topLevelComment": {"snippet": {"textOriginal": comment_text}},
                    }
                },
            )
            c_resp = c_req.execute()
            return c_resp.get("id"), None
        except Exception as exc:
            last_err = str(exc)
            if attempt + 1 < max_attempts:
                time.sleep(2.0 * (attempt + 1))
    return None, last_err


def _resolve_default_privacy(privacy: Optional[str], auto_public: bool = False) -> str:
    if auto_public:
        return "public"
    cand = (privacy or os.environ.get("YOUTUBE_DEFAULT_PRIVACY") or "public").strip().lower()
    if cand in ("public", "unlisted", "private"):
        return cand
    return "public"


def upload_youtube_shorts(
    meta_path: str = DEFAULT_META_PATH,
    video_path: Optional[str] = None,
    token_path: str = DEFAULT_TOKEN_PATH,
    client_secret_path: Optional[str] = None,
    last_upload_path: str = DEFAULT_LAST_UPLOAD_PATH,
    privacy: str = "public",
    publish_at: Optional[str] = None,
    post_comment: bool = True,
    force: bool = False,
    dry_run: bool = False,
    non_interactive: bool = False,
    authenticate: bool = False,
    require_auth_in_dry_run: bool = False,
    auto_public: bool = False,
    publish_video_id: Optional[str] = None,
    youtube_service: Any = None,
) -> Dict[str, Any]:
    """YouTube Shorts 업로드(또는 인증/드라이런/기존 영상 공개 전환) 수행."""
    resolved_privacy = _resolve_default_privacy(privacy, auto_public=auto_public)
    if authenticate and not video_path and not publish_video_id and not os.path.exists(meta_path):
        creds, used_secret = load_or_refresh_credentials(
            token_path=token_path,
            client_secret_path=client_secret_path,
            non_interactive=False,
            authenticate=True,
        )
        return {
            "status": "AUTHENTICATED",
            "token_path": os.path.abspath(token_path),
            "client_secret_found": bool(used_secret),
            "valid": bool(getattr(creds, "valid", False)),
        }

    meta: Dict[str, Any] = {}
    if os.path.exists(meta_path):
        with open(meta_path, "r", encoding="utf-8") as fp:
            meta = json.load(fp)

    title, desc, tags, cat_id, lang, pinned_comment = sanitize_metadata(meta)

    if publish_video_id:
        if youtube_service is None:
            from googleapiclient.discovery import build

            creds, _ = load_or_refresh_credentials(
                token_path=token_path,
                client_secret_path=client_secret_path,
                non_interactive=non_interactive,
                authenticate=authenticate,
            )
            youtube_service = build("youtube", "v3", credentials=creds, cache_discovery=False)

        target_priv = "private" if publish_at else resolved_privacy
        st_body: Dict[str, Any] = {"privacyStatus": target_priv, "selfDeclaredMadeForKids": False}
        if publish_at:
            st_body["publishAt"] = publish_at
        youtube_service.videos().update(
            part="status",
            body={"id": publish_video_id, "status": st_body},
        ).execute()
        comment_id = None
        comment_warning = None
        if post_comment and pinned_comment:
            comment_id, comment_warning = _post_pinned_comment_with_retry(
                youtube_service, publish_video_id, pinned_comment, target_priv, initial_delay_s=2.0,
            )
        shorts_url = f"https://youtube.com/shorts/{publish_video_id}"
        v_sha = file_sha256(video_path or meta.get("video_path")) if (video_path or (meta.get("video_path") and os.path.isfile(str(meta.get("video_path"))))) else ""
        rec = {
            "video_id": publish_video_id,
            "url": shorts_url,
            "sha256": v_sha,
            "title": title,
            "privacy": target_priv,
            "publish_at": publish_at,
            "uploaded_at": datetime.now().isoformat(timespec="seconds"),
            "comment_id": comment_id,
        }
        _atomic_write_json(last_upload_path, rec)
        return {
            "status": "PUBLISHED_UPDATED",
            "video_id": publish_video_id,
            "url": shorts_url,
            "privacy": target_priv,
            "comment_id": comment_id,
            "comment_warning": comment_warning,
        }

    v_path = video_path or meta.get("video_path")
    if not v_path or not os.path.isfile(v_path):
        raise FileNotFoundError(f"업로드할 MP4 파일을 찾을 수 없습니다: {v_path}")

    v_sha = file_sha256(v_path)
    v_size = os.path.getsize(v_path)

    # 멱등성 중복 체크
    if not force and not dry_run and os.path.isfile(last_upload_path):
        try:
            with open(last_upload_path, "r", encoding="utf-8") as fp:
                prev = json.load(fp)
            if prev.get("sha256") == v_sha and prev.get("video_id"):
                return {
                    "status": "SKIPPED_DUPLICATE",
                    "video_id": prev["video_id"],
                    "url": prev.get("url") or f"https://youtube.com/shorts/{prev['video_id']}",
                    "sha256": v_sha,
                    "title": prev.get("title", title),
                }
        except Exception:
            pass

    if dry_run:
        found_secret = discover_client_secret(client_secret_path)
        auth_status = "AUTHENTICATED"
        try:
            if youtube_service is None:
                load_or_refresh_credentials(
                    token_path=token_path,
                    client_secret_path=found_secret,
                    non_interactive=True,
                    authenticate=False,
                )
        except AuthRequiredError:
            auth_status = "AUTH_REQUIRED"
            if require_auth_in_dry_run:
                raise
        return {
            "status": "DRY_RUN_OK",
            "auth_status": auth_status,
            "client_secret_found": bool(found_secret),
            "client_secret_basename": os.path.basename(found_secret) if found_secret else None,
            "token_exists": os.path.isfile(token_path),
            "video_path": os.path.abspath(v_path),
            "video_size_bytes": v_size,
            "sha256": v_sha,
            "title": title,
            "privacy": "private" if publish_at else resolved_privacy,
            "publish_at": publish_at,
        }

    if youtube_service is None:
        from googleapiclient.discovery import build

        creds, _ = load_or_refresh_credentials(
            token_path=token_path,
            client_secret_path=client_secret_path,
            non_interactive=non_interactive,
            authenticate=authenticate,
        )
        youtube_service = build("youtube", "v3", credentials=creds, cache_discovery=False)

    from googleapiclient.http import MediaIoBaseUpload

    status_body: Dict[str, Any] = {
        "privacyStatus": "private" if publish_at else resolved_privacy,
        "selfDeclaredMadeForKids": False,
    }
    if publish_at:
        status_body["publishAt"] = publish_at

    body = {
        "snippet": {
            "title": title,
            "description": desc,
            "tags": tags,
            "categoryId": cat_id,
            "defaultLanguage": lang,
            "defaultAudioLanguage": lang,
        },
        "status": status_body,
    }

    with open(v_path, "rb") as video_fd:
        media = MediaIoBaseUpload(video_fd, mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
        req = youtube_service.videos().insert(
            part="snippet,status",
            body=body,
            media_body=media,
        )
        resp = _resumable_insert_with_retry(req)
    vid = str(resp["id"])
    shorts_url = f"https://youtube.com/shorts/{vid}"

    comment_id = None
    comment_warning = None
    if post_comment and pinned_comment:
        comment_id, comment_warning = _post_pinned_comment_with_retry(
            youtube_service, vid, pinned_comment, status_body["privacyStatus"],
        )

    receipt_record = {
        "video_id": vid,
        "url": shorts_url,
        "sha256": v_sha,
        "title": title,
        "privacy": status_body["privacyStatus"],
        "publish_at": publish_at,
        "uploaded_at": datetime.now().isoformat(timespec="seconds"),
        "comment_id": comment_id,
    }
    _atomic_write_json(last_upload_path, receipt_record)

    return {
        "status": "UPLOADED",
        "video_id": vid,
        "url": shorts_url,
        "sha256": v_sha,
        "title": title,
        "comment_id": comment_id,
        "comment_warning": comment_warning,
    }


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="YouTube Shorts 공식 API 업로더")
    p.add_argument("--meta", default=DEFAULT_META_PATH)
    p.add_argument("--video", default=None)
    p.add_argument("--token", default=DEFAULT_TOKEN_PATH)
    p.add_argument("--client-secret", default=None)
    p.add_argument("--privacy", choices=("public", "unlisted", "private"), default="public")
    p.add_argument("--auto-public", action="store_true", help="환경변수 무시하고 즉시 전체 공개(public) 업로드")
    p.add_argument("--publish-video-id", default=None, help="기존 비공개/일부공개 Video ID를 공개 전환 + 댓글 게시")
    p.add_argument("--publish-at", default=None, help="RFC3339 예약 공개 시각 (예: 2026-12-09T16:00:00+09:00)")
    p.add_argument("--post-comment", dest="post_comment", action="store_true", help="메타데이터 pinned_comment 자동 게시(기본 활성)")
    p.add_argument("--no-post-comment", dest="post_comment", action="store_false", help="업로드 후 고정 댓글 게시 생략")
    p.set_defaults(post_comment=True)
    p.add_argument("--force", action="store_true", help="동일 SHA-256 중복 업로드 방지 무시")
    p.add_argument("--dry-run", action="store_true", help="실제 업로드 없이 검증만 수행")
    p.add_argument("--non-interactive", action="store_true", help="토큰 누락/만료 시 exit code 2 (AUTH_REQUIRED)")
    p.add_argument("--authenticate", action="store_true", help="브라우저 Google OAuth 최초 인증")
    p.add_argument("--require-auth-in-dry-run", action="store_true")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        res = upload_youtube_shorts(
            meta_path=args.meta,
            video_path=args.video,
            token_path=args.token,
            client_secret_path=args.client_secret,
            privacy=args.privacy,
            publish_at=args.publish_at,
            post_comment=args.post_comment,
            force=args.force,
            dry_run=args.dry_run,
            non_interactive=args.non_interactive,
            authenticate=args.authenticate,
            require_auth_in_dry_run=args.require_auth_in_dry_run,
            auto_public=args.auto_public,
            publish_video_id=args.publish_video_id,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return EXIT_OK
    except AuthRequiredError as exc:
        print(f"⚠️ [AUTH_REQUIRED] {exc}", file=sys.stderr)
        return EXIT_AUTH_REQUIRED
    except Exception as exc:
        print(f"❌ [업로드 실패] {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
